"""One subagent run's lifecycle loop (``drive``) in isolation: what a kill or
cancel notice reports, and what the run spends against the budget."""

import asyncio
from dataclasses import replace
from typing import Any

import pytest
from sqlalchemy.ext.asyncio import AsyncEngine

from chief.agent.model_defaults import ModelDefaults
from chief.budget import Budget
from chief.config import ProfileSpec
from chief.persistence.db import make_session_factory
from chief.provider.base import Completion, ToolCall, ToolSpec, Usage
from chief.subagents import AgentDef
from chief.subagents.drive import Report, RunDeps, drive
from chief.subagents.run import RunTools, SubagentRun
from chief.tools import Tool, ToolRegistry
from tests.fakes import (
    FakeProvider,
    step_tools,
    step_turns,
    text_turn,
    tool_turn,
)

AGENT = AgentDef(
    name="researcher", description=".", system_prompt="Go.", tools=(), model=None
)


def make_run(
    messages: list[dict[str, Any]] | None = None, agent: AgentDef = AGENT
) -> SubagentRun:
    return SubagentRun(
        id="sub:cli:a:abc123",
        parent_key="cli:a",
        parent_channel="cli",
        agent=agent,
        task="dig",
        messages=messages or [{"role": "user", "content": "dig"}],
    )


def costed_call(cost: float) -> list[Any]:
    call = ToolCall(id="c1", name="slow", arguments={})
    return [
        Completion(
            text="looked at 3 of 5 files", tool_calls=(call,), usage=Usage(cost=cost)
        )
    ]


def blocking_tools(release: asyncio.Event) -> ToolRegistry:
    async def slow() -> str:
        await release.wait()
        return "done"

    registry = ToolRegistry()
    registry.register(Tool(ToolSpec(name="slow", description=".", parameters={}), slow))
    return registry


def test_progress_is_the_last_assistant_text_even_mid_turn() -> None:
    run = make_run()
    assert run.progress() == "(none yet)"
    run.messages.append({"role": "assistant", "content": "looked at 3 of 5"})
    run.messages.append({"role": "tool", "tool_call_id": "c1", "content": "x"})
    run.messages.append({"role": "assistant", "content": None})
    assert run.progress() == "looked at 3 of 5"


def into(reports: list[str]) -> Report:
    async def report(_run: SubagentRun, text: str) -> None:
        reports.append(text)

    return report


async def test_a_cancelled_turn_still_records_its_spend_and_progress(
    engine: AsyncEngine,
) -> None:
    budget = Budget(make_session_factory(engine), cap_usd=0)
    run = make_run()
    run.cancelled_by = "owner"
    reports: list[str] = []
    provider = FakeProvider([costed_call(0.5)])
    deps = RunDeps(provider, lambda: "m", asyncio.Semaphore(1), budget=budget)
    tools = RunTools(blocking_tools(asyncio.Event()), run)
    job = asyncio.create_task(drive(run, tools, deps, into(reports), lambda: 60))
    while not run.messages[-1].get("tool_calls"):  # parked in the slow tool
        await asyncio.sleep(0)
    job.cancel()
    await asyncio.gather(job, return_exceptions=True)
    assert (await budget.status()).spent == 0.5
    [notice] = reports
    assert notice.startswith("cancelled by owner")
    assert "last progress: looked at 3 of 5 files" in notice


async def test_a_runs_spend_is_charged_to_the_squad_its_parent_is_in(
    engine: AsyncEngine,
) -> None:
    budget = Budget(make_session_factory(engine), cap_usd=0)
    asked: list[str] = []

    async def charged_to(parent: str) -> str | None:
        asked.append(parent)
        return "1@site"

    release = asyncio.Event()
    release.set()
    reports: list[str] = []
    run = make_run()
    provider = FakeProvider([costed_call(0.5), text_turn("done")])
    deps = RunDeps(
        provider,
        lambda: "m",
        asyncio.Semaphore(1),
        budget=budget,
        charged_to=charged_to,
    )
    await drive(
        run, RunTools(blocking_tools(release), run), deps, into(reports), lambda: 60
    )
    assert reports == ["done"]
    assert asked == ["cli:a", "cli:a"]  # asked at each of the two calls
    assert (await budget.squad_spend("1@site")).spent == 0.5


async def test_an_exhausted_budget_stops_a_run_or_downgrades_it(
    engine: AsyncEngine,
) -> None:
    budget = Budget(make_session_factory(engine), cap_usd=1.0)
    await budget.record("cli:a", 1.0)
    reports: list[str] = []
    provider = FakeProvider([])
    run = make_run()
    deps = RunDeps(provider, lambda: "m", asyncio.Semaphore(1), budget=budget)
    await drive(
        run,
        RunTools(ToolRegistry(), run),
        deps,
        into(reports),
        lambda: 60,
    )
    assert run.outcome == "budget"
    assert provider.calls == []
    assert reports[0].startswith("stopped: budget exhausted")

    provider = FakeProvider([text_turn("cheap answer")])
    run = make_run(agent=replace(AGENT, model="pinned", effort="high"))
    deps = RunDeps(
        provider,
        lambda: "m",
        asyncio.Semaphore(1),
        budget=budget,
        downgrade_model=lambda: "cheap",
    )
    await drive(
        run,
        RunTools(ToolRegistry(), run),
        deps,
        into(reports),
        lambda: 60,
    )
    assert provider.models == ["cheap"]
    assert reports[1] == "cheap answer"


async def test_a_run_that_spends_the_rest_mid_turn_moves_to_the_downgrade(
    engine: AsyncEngine,
) -> None:
    budget = Budget(make_session_factory(engine), cap_usd=1.0)
    reports: list[str] = []
    provider = FakeProvider(
        [costed_call(0.6), costed_call(0.6), text_turn("cheap answer")]
    )
    run = make_run()
    deps = RunDeps(
        provider,
        lambda: "m",
        asyncio.Semaphore(1),
        budget=budget,
        downgrade_model=lambda: "cheap",
    )
    await drive(
        run,
        RunTools(ToolRegistry(), run),
        deps,
        into(reports),
        lambda: 60,
    )
    # Two calls spend $1.20 of $1.00; the run carries on, on the downgrade.
    assert provider.models == ["m", "m", "cheap"]
    assert reports == ["cheap answer"]


async def test_a_final_answer_that_spends_the_rest_is_still_delivered(
    engine: AsyncEngine,
) -> None:
    budget = Budget(make_session_factory(engine), cap_usd=1.0)
    reports: list[str] = []
    provider = FakeProvider([[Completion(text="the answer", usage=Usage(cost=1.5))]])
    run = make_run()
    deps = RunDeps(provider, lambda: "m", asyncio.Semaphore(1), budget=budget)
    await drive(
        run,
        RunTools(ToolRegistry(), run),
        deps,
        into(reports),
        lambda: 60,
    )
    assert reports == ["the answer"]


async def test_a_run_with_no_model_follows_the_live_default() -> None:
    live = ["m"]
    provider = FakeProvider([text_turn("ok")])
    live[0] = "n"
    run = make_run()
    deps = RunDeps(provider, lambda: live[0], asyncio.Semaphore(1))
    await drive(run, RunTools(ToolRegistry(), run), deps, into([]), lambda: 60)
    assert provider.models == ["n"]


async def test_a_run_with_its_own_model_ignores_the_live_default() -> None:
    provider = FakeProvider([text_turn("ok")])
    run = make_run(agent=replace(AGENT, model="pinned"))
    deps = RunDeps(provider, lambda: "n", asyncio.Semaphore(1))
    await drive(run, RunTools(ToolRegistry(), run), deps, into([]), lambda: 60)
    assert provider.models == ["pinned"]


async def test_a_run_sends_its_agent_effort_on_every_call() -> None:
    provider = FakeProvider([text_turn("ok")])
    run = make_run(agent=replace(AGENT, effort="high"))
    deps = RunDeps(provider, lambda: "n", asyncio.Semaphore(1))
    await drive(run, RunTools(ToolRegistry(), run), deps, into([]), lambda: 60)
    assert [s.effort for s in provider.samplings] == ["high"]


@pytest.mark.parametrize(
    ("model", "effort", "asked"),
    [(None, None, "high"), (None, "low", "low"), ("haiku", None, None)],
)
async def test_a_run_with_no_effort_takes_the_default_on_the_default_model(
    model: str | None, effort: str | None, asked: str | None
) -> None:
    provider = FakeProvider([text_turn("ok")])
    run = make_run(agent=replace(AGENT, model=model, effort=effort))
    defaults = ModelDefaults({"one": ProfileSpec("n", "high")}, "one")
    deps = RunDeps(
        provider,
        lambda: defaults.model,
        asyncio.Semaphore(1),
        default_effort=defaults.inherited_effort,
    )
    await drive(run, RunTools(ToolRegistry(), run), deps, into([]), lambda: 60)
    assert [s.effort for s in provider.samplings] == [asked]


async def test_a_run_whose_parent_squad_is_stopped_makes_no_call() -> None:
    reports: list[str] = []
    provider = FakeProvider([text_turn("never sent")])
    run = make_run()

    async def stopped(parent: str) -> bool:
        return parent == "cli:a"

    deps = RunDeps(provider, lambda: "m", asyncio.Semaphore(1), stopped=stopped)
    await drive(run, RunTools(ToolRegistry(), run), deps, into(reports), lambda: 60)

    assert provider.calls == []
    assert reports == [run.ended("stopped with its squad")]


async def test_a_squad_stopped_during_a_tool_ends_the_run_with_no_further_call() -> (
    None
):
    held: set[str] = set()

    async def stop_parent() -> str:
        held.add("cli:a")
        return "done"

    registry = ToolRegistry()
    registry.register(
        Tool(ToolSpec(name="stop_parent", description=".", parameters={}), stop_parent)
    )
    provider = FakeProvider([tool_turn("stop_parent", {}), text_turn("never sent")])
    run = make_run()
    reports: list[str] = []

    async def stopped(parent: str) -> bool:
        return parent in held

    deps = RunDeps(provider, lambda: "m", asyncio.Semaphore(1), stopped=stopped)
    await drive(run, RunTools(registry, run), deps, into(reports), lambda: 60)

    assert len(provider.calls) == 1
    assert [m["role"] for m in run.messages] == ["user", "assistant", "tool"]
    assert run.messages[-1]["content"] == "done"
    assert reports == [run.ended("stopped with its squad")]


async def test_a_run_whose_model_is_missing_runs_on_the_default(
    engine: AsyncEngine,
) -> None:
    provider = FakeProvider([text_turn("done")])
    reports: list[str] = []
    run = make_run(agent=replace(AGENT, model="gone"))
    deps = RunDeps(
        provider,
        lambda: "m",
        asyncio.Semaphore(1),
        own_model=lambda model: None if model == "gone" else model,
    )
    await drive(run, RunTools(ToolRegistry(), run), deps, into(reports), lambda: 60)
    assert provider.models == ["m"]
    assert reports == [
        "done\n\nNote: 'gone' is no profile or model now, so it ran on the default."
    ]
    assert run.agent.model == "gone"


async def test_a_run_of_many_tool_calls_finishes_with_its_own_answer() -> None:
    reports: list[str] = []
    provider = FakeProvider([*step_turns(150), text_turn("all done")])
    run = make_run()
    deps = RunDeps(provider, lambda: "m", asyncio.Semaphore(1))
    await drive(run, RunTools(step_tools(), run), deps, into(reports), lambda: 60)

    assert (run.outcome, reports) == ("finished", ["all done"])
    assert len(provider.calls) == 151


@pytest.mark.parametrize(
    ("script", "stopped", "outcome"),
    [
        ([text_turn("done")], False, "finished"),
        ([tool_turn("finish", {"result": "done"})], False, "finished"),
        ([RuntimeError("no backend")], False, "failed"),
        ([], True, "squad"),
    ],
)
async def test_how_a_run_ended_is_kept_as_a_code(
    script: list[Any], stopped: bool, outcome: str
) -> None:
    async def is_stopped(parent: str) -> bool:
        return stopped

    run = make_run()
    deps = RunDeps(
        FakeProvider(script), lambda: "m", asyncio.Semaphore(1), stopped=is_stopped
    )
    tools = RunTools(ToolRegistry(), run)
    await drive(run, tools, deps, into([]), lambda: 60)
    assert (run.outcome, run.ended_at is not None) == (outcome, True)


async def test_a_run_that_waits_too_long_for_its_answer_ran_out_of_time() -> None:
    run = make_run()
    run.messaged_parent = True
    deps = RunDeps(FakeProvider([text_turn("?")]), lambda: "m", asyncio.Semaphore(1))
    await drive(run, RunTools(ToolRegistry(), run), deps, into([]), lambda: 0.01)
    assert run.outcome == "timed_out"
