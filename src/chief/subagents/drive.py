"""A subagent run's lifecycle loop (PRD #308).

A run that never messaged its parent auto-finishes when a turn ends, its last
text the result. Once it has, a turn ending means idle — it waits for the
parent's answer and finishes only by calling ``finish`` (or is killed by the
idle timeout, which waits while a card of its is open). Spend is recorded per model
call, so a cancel loses none, and a spent budget downgrades the run's model or stops
it.
"""

import asyncio
import logging
from collections.abc import Awaitable, Callable
from contextlib import AbstractAsyncContextManager
from dataclasses import dataclass
from functools import partial
from typing import Any

from chief.agent.compaction import Compactor
from chief.agent.loop import run_turn
from chief.agent.turn_budget import SpendStop
from chief.budget import Budget, BudgetState
from chief.hooks.posttool import PostTool
from chief.provider.base import Provider, Usage
from chief.provider.markers import strip_tags
from chief.subagents.compaction import shorten_run
from chief.subagents.run import SubagentRun
from chief.subagents.slots import MemberSlots
from chief.tools import ToolDispatcher

logger = logging.getLogger(__name__)


async def _never_stopped(parent: str) -> bool:
    """No squad is stopped (the default)."""
    return False


def _no_downgrade() -> str | None:
    """No downgrade model is set (the default)."""
    return None


def _as_named(model: str | None) -> str | None:
    """No named model is missing (the default)."""
    return model


def _default_limit(named: str | None) -> int | float | None:
    """A run compacts at the default limit (the default)."""
    return None


def _no_default(model: str, named: str | None) -> str | None:
    """No default effort is set (the default)."""
    return None


async def _never_charged(parent: str) -> str | None:
    """Charge a run's calls to no squad (the default)."""
    return None


@dataclass
class RunDeps:
    """What every run's loop shares.

    Attributes:
        provider: Model provider.
        default_model: Returns the model for a run whose agent names none;
            read on every turn, so a live change reaches runs already going.
        slots: Cap on turns running at once.
        budget: Spend budget, if any.
        post_tool: Tool-result screen (the core injection screen runs inside
            the subagent).
        downgrade_model: Returns the model to fall back to once the budget is
            spent, None to stop the run.
        own_model: Returns the model of what an agent names, a model or a
            profile, if it can run, else None.
        member_slots: Holds the turns of runs a squad member spawned, apart
            from ``slots``; None sends every run through ``slots``.
        stopped: Returns whether a parent thread's squad is stopped; a run
            whose parent is stopped makes no further call and ends.
        charged_to: Returns the squad a run's calls are charged to, given its
            parent thread; None charges none.
        default_effort: Returns the effort of a run that has none of its own, on
            a given model and under what its agent names (a profile's effort
            counts), or None to leave it to the model.
        compactor: Shortens a run's history, if any.
        own_limit: Returns the compaction limit of the profile an agent names,
            None for the default's; read before every model call.
    """

    provider: Provider
    default_model: Callable[[], str]
    slots: asyncio.Semaphore
    budget: Budget | None = None
    post_tool: PostTool | None = None
    downgrade_model: Callable[[], str | None] = _no_downgrade
    own_model: Callable[[str | None], str | None] = _as_named
    member_slots: MemberSlots | None = None
    stopped: Callable[[str], Awaitable[bool]] = _never_stopped
    charged_to: Callable[[str], Awaitable[str | None]] = _never_charged
    default_effort: Callable[[str, str | None], str | None] = _no_default
    compactor: Compactor | None = None
    own_limit: Callable[[str | None], int | float | None] = _default_limit


# Hands a run's ending (result or kill notice) to the pool, for its parent.
Report = Callable[[SubagentRun, str], Awaitable[None]]


async def _drop_delta(text: str) -> None:
    """Subagents stream to no one."""


async def drive(
    run: SubagentRun,
    tools: ToolDispatcher,
    deps: RunDeps,
    report: Report,
    idle_timeout: Callable[[], float],
    on_card: Callable[[], bool] = lambda: False,
) -> None:
    """Run turns until the run finishes, times out idle, fails, or is cancelled.

    Every ending is reported to the parent, except a silent cancel.

    Args:
        run: The run to drive.
        tools: Dispatcher for the run's tool calls.
        deps: Dependencies shared by every run.
        report: Hands the run's ending to the pool.
        idle_timeout: Returns the idle limit in seconds, read when the run goes
            idle so a retune applies.
        on_card: Whether a card of the run waits for an answer; the run is then not
            stopped for being idle.
    """

    async def committed(_message: dict[str, Any]) -> None:
        run.changed()  # what it last said, and what that call cost

    async def end(outcome: str, text: str) -> None:
        run.close(outcome)
        if run.lost_model:
            text = (
                f"{text}\n\nNote: {run.lost_model!r} is no profile or model now, "
                "so it ran on the default."
            )
        await report(run, text)

    try:
        while True:
            if await deps.stopped(run.parent_key):
                return await end("squad", run.ended("stopped with its squad"))
            status = await deps.budget.status() if deps.budget is not None else None
            exhausted = status is not None and status.state is BudgetState.EXHAUSTED
            model = _model(run, deps, exhausted)
            spend = SpendStop(status)

            async def spent(usage: Usage, spend: SpendStop = spend) -> None:
                # Recorded per call, so a cancel loses nothing.
                run.usage = run.usage + usage
                if deps.budget is not None:
                    charged = await deps.charged_to(run.parent_key)
                    key = f"subagent:{run.agent.name}"
                    await deps.budget.record(key, usage.cost, charged)
                await spend.on_usage(usage)

            async def stop(spend: SpendStop = spend) -> bool:
                return (
                    run.finished_result is not None
                    or spend.stop()
                    or await deps.stopped(run.parent_key)
                )

            if model is None:
                return await end("budget", run.ended("stopped: budget exhausted"))
            run.model = model
            # The model for a spent budget is on no profile.
            named = None if exhausted else run.agent.model
            run.effort = run.agent.effort or deps.default_effort(model, named)
            shorten = None
            if deps.compactor is not None:
                shorten = partial(
                    shorten_run,
                    compactor=deps.compactor,
                    run=run,
                    model=model,
                    tools=tools,
                    own_limit=partial(deps.own_limit, named),
                    on_usage=spent,
                )
            run.set_state("queued")
            async with _slot(run, deps):  # held only while a turn runs, never idle
                run.set_state("working")
                result = await run_turn(
                    provider=deps.provider,
                    model=model,
                    effort=run.effort,
                    messages=run.messages,
                    tools=tools,
                    on_delta=_drop_delta,
                    post_tool=deps.post_tool,
                    on_commit=committed,
                    injections=run,
                    stop=stop,
                    on_usage=spent,
                    before_call=shorten,
                    shorten=shorten and partial(shorten, refused=True),
                    undelivered=True,  # the parent reads only the final reply
                )
            if run.finished_result is not None:
                return await end("finished", strip_tags(run.finished_result))
            cut = run.messages[-1].get("role") != "assistant"
            if cut and (spend.stop() or await deps.stopped(run.parent_key)):
                # A stop cut the turn off after a tool batch (a final answer that
                # spent the rest is still delivered): downgrade, or end as stopped.
                continue
            if not run.inbox and not run.messaged_parent:
                # Only chief's own text says the turn ran out of tool calls.
                how = "failed" if result.from_host else "finished"
                return await end(how, result.text)
            timeout = idle_timeout()
            while not await _await_message(run, timeout):
                # The owner may take longer over a card than a run may sit idle.
                if not on_card():
                    how = run.ended(f"killed: idle {_span(timeout)}")
                    return await end("timed_out", how)
            run.messages.extend(await run.take())
    except asyncio.CancelledError:
        if run.cancelled_by is not None:
            await end("cancelled", run.ended(f"cancelled by {run.cancelled_by}"))
        raise
    except Exception as exc:  # a dead provider must still reach the parent
        logger.exception("subagent %s failed", run.id)
        await end("failed", run.ended(f"failed: {exc}"))


def _slot(run: SubagentRun, deps: RunDeps) -> AbstractAsyncContextManager[object]:
    """The slot a run's next turn takes: its member pool, else the shared cap."""
    if deps.member_slots is None:
        return deps.slots
    return deps.member_slots.hold(run.parent_key, deps.slots)


def _model(run: SubagentRun, deps: RunDeps, exhausted: bool) -> str | None:
    """Pick the run's next model: its own, else the downgrade, else None (stop)."""
    if exhausted:
        return deps.downgrade_model()
    own = deps.own_model(run.agent.model)
    if run.agent.model and own is None:
        run.lost_model = run.agent.model
    return own or deps.default_model()


def _span(seconds: float) -> str:
    return f"{seconds / 60:.0f} min" if seconds >= 60 else f"{seconds:g}s"


async def _await_message(run: SubagentRun, timeout: float) -> bool:
    """Wait (idle) for a message; False when the idle timeout passes first."""
    if run.inbox:
        return True
    run.set_state("asked")
    run.wake.clear()
    try:
        await asyncio.wait_for(run.wake.wait(), timeout)
    except TimeoutError:
        return False
    return True
