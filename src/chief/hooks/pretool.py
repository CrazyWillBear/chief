"""The pre_tool seam: let a package decide a gray-zone tool call.

A ``pre_tool`` hook gets the :class:`ToolCall`, the session's
:class:`ToolContext`, and the :class:`Turn` so far, and answers one
:class:`Verdict`, a :class:`Ruling` (a verdict and why), or None ("no
opinion"). The gate consults the hooks last, only for
calls that ``never``, the owner-only rules, core's allow-outright rules, the
approved list and ``read_only`` all left undecided
(``chief.gate.GatedTools.dispatch``).

Verdicts combine strictest-first: any DENY wins, else any ASK, else any ALLOW.
A hook that raises, times out, or returns anything else counts as ASK — the
gate fails toward the owner's card, never toward running the call.

Any installed package may register one (owner decision, see SECURITY.md): a
package already runs in-process, so this grants no power it lacked.
"""

import asyncio
import logging
from collections.abc import Awaitable, Callable
from contextvars import ContextVar
from dataclasses import dataclass
from enum import Enum
from typing import TYPE_CHECKING, Any

from chief.provider.base import ToolCall
from chief.provider.images import TASKS_KEY
from chief.tools import ToolContext

if TYPE_CHECKING:
    from chief.hooks.registry import HookRegistry


class Verdict(Enum):
    """A pre_tool hook's decision on one call."""

    ALLOW = "allow"
    DENY = "deny"
    ASK = "ask"


@dataclass(frozen=True)
class Ruling:
    """A verdict and why.

    Attributes:
        verdict: The decision.
        reason: Shown on the card and told to the agent; may be empty.
    """

    verdict: Verdict
    reason: str = ""


@dataclass(frozen=True)
class Turn:
    """The running turn's transcript, as a pre_tool hook sees it.

    Attributes:
        messages: The transcript so far; a hook gets it without the open-tasks
            message (``TASKS_KEY``).
        start: Index of the message that started this turn. Messages injected
            mid-turn come after it, so it is the only reliable turn boundary.
    """

    messages: list[dict[str, Any]]
    start: int


PreToolHook = Callable[
    [ToolCall, ToolContext, Turn], Awaitable[Verdict | Ruling | None]
]
PreToolEntry = tuple[str, PreToolHook]
# (thread_key): whether the package decides that thread's undecided calls now.
CoversHook = Callable[[str], Awaitable[bool]]
# (thread_key): whether the owner chose, for that very thread, to keep its cards.
KeepsCardsHook = Callable[[str], Awaitable[bool]]
# (new thread, the thread whose agent made it): told once, after it exists.
SessionMadeHook = Callable[[str, str], Awaitable[None]]
# What the gate calls: the deciding ``(package, ruling)``, or None.
PreTool = Callable[[ToolCall, ToolContext], Awaitable[tuple[str, Ruling] | None]]

# The turn running in this task. ``run_turn`` sets it around each dispatch, so
# the gate (reached through the ``ToolDispatcher`` protocol, which carries no
# transcript) can hand it to hooks without widening that protocol for every
# dispatcher. Session and subagent turns each set their own.
CURRENT_TURN: ContextVar[Turn | None] = ContextVar("CURRENT_TURN", default=None)

_RANK = {Verdict.ALLOW: 0, Verdict.ASK: 1, Verdict.DENY: 2}


async def run_pre_tool(
    entries: list[PreToolEntry],
    call: ToolCall,
    context: ToolContext,
    turn: Turn,
    timeout: float,
    logger: logging.Logger,
) -> tuple[str, Ruling] | None:
    """Run the pre_tool hooks and combine their verdicts strictest-first.

    Args:
        entries: The ``(package, hook)`` pairs, in registry order.
        call: The call being gated.
        context: The calling session's thread, channel and subagent.
        turn: The turn so far.
        timeout: Seconds each hook may take.
        logger: Where failed hooks are logged.

    Returns:
        The strictest ``(package, ruling)``, None when every hook abstained.
        Packages that tie share the first one's name, their reasons joined.
    """
    strictest: tuple[str, Ruling] | None = None
    for name, fn in entries:
        try:
            answer = await asyncio.wait_for(fn(call, context, turn), timeout)
        except Exception:
            logger.error(
                "pre_tool hook %r failed; asking the owner", name, exc_info=True
            )
            answer = Verdict.ASK
        if answer is None:
            continue
        ruling = _ruling(answer)
        if ruling is None:
            logger.error("pre_tool hook %r returned %r; asking the owner", name, answer)
            ruling = Ruling(Verdict.ASK)
        if strictest is None or _RANK[ruling.verdict] > _RANK[strictest[1].verdict]:
            strictest = (name, ruling)
        elif ruling.verdict is strictest[1].verdict:
            reasons = [r for r in (strictest[1].reason, ruling.reason) if r]
            strictest = (strictest[0], Ruling(ruling.verdict, "; ".join(reasons)))
        if ruling.verdict is Verdict.DENY:
            break  # nothing outranks it
    return strictest


async def covered(
    entries: list[tuple[str, CoversHook]],
    thread_key: str,
    timeout: float,
    logger: logging.Logger,
) -> bool:
    """Report whether any package decides a thread's calls in place of cards.

    Args:
        entries: The ``(package, hook)`` pairs, in registry order.
        thread_key: The thread.
        timeout: Seconds each hook may take.
        logger: Where failed hooks are logged; a failed one covers nothing.
    """
    return await _any_true("covers", entries, thread_key, timeout, logger, False)


async def keeps_cards(
    entries: list[tuple[str, KeepsCardsHook]],
    thread_key: str,
    timeout: float,
    logger: logging.Logger,
) -> bool:
    """Report whether the owner chose, for one thread, to keep its approval cards.

    Args:
        entries: The ``(package, hook)`` pairs, in registry order; none means no.
        thread_key: The thread.
        timeout: Seconds each hook may take.
        logger: Where failed hooks are logged; a failed one counts as yes, so the
            owner is asked.
    """
    return await _any_true("keeps_cards", entries, thread_key, timeout, logger, True)


def made_session(
    hooks: "HookRegistry | None", timeout: float, logger: logging.Logger
) -> SessionMadeHook:
    """Build the callable core calls when one chat's agent makes another.

    Args:
        hooks: Registry to read ``session_made`` hooks from, or None.
        timeout: Seconds each hook may take.
        logger: Where failed hooks are logged; a failed one does not stop the rest.
    """

    async def told(new_thread: str, maker_thread: str) -> None:
        if hooks is None:
            return
        for name, fn in hooks.session_made():
            try:
                await asyncio.wait_for(fn(new_thread, maker_thread), timeout)
            except Exception:
                logger.error("session_made hook %r failed", name, exc_info=True)

    return told


async def _any_true(
    kind: str,
    entries: list[tuple[str, Callable[[str], Awaitable[bool]]]],
    thread_key: str,
    timeout: float,
    logger: logging.Logger,
    on_failure: bool,
) -> bool:
    """Ask hooks about a thread until one says yes; a failed one says ``on_failure``."""
    for name, fn in entries:
        try:
            answer = await asyncio.wait_for(fn(thread_key), timeout)
        except Exception:
            logger.error("%s hook %r failed", kind, name, exc_info=True)
            answer = on_failure
        if answer:
            return True
    return False


def _ruling(answer: object) -> Ruling | None:
    """Read a hook's answer; None when it is malformed."""
    if isinstance(answer, Verdict):
        return Ruling(answer)
    if (
        isinstance(answer, Ruling)
        and isinstance(answer.verdict, Verdict)
        and isinstance(answer.reason, str)
    ):
        return answer
    return None


def _without_tasks(turn: Turn) -> Turn:
    """Leave out the open-tasks message; ``start`` stays on the same message."""
    shown = [m for m in turn.messages if TASKS_KEY not in m]
    before = sum(TASKS_KEY in m for m in turn.messages[: turn.start])
    return Turn(shown, turn.start - before)


def tool_decider(
    hooks: "HookRegistry | None", timeout: float, logger: logging.Logger
) -> PreTool | None:
    """Build the ``pre_tool`` callable the gate takes.

    Args:
        hooks: Registry to read pre_tool hooks from, or None.
        timeout: Seconds each hook may take.
        logger: Where failed hooks are logged.

    Returns:
        The deciding callable, or None when there is no registry.
    """
    if hooks is None:
        return None

    async def decide(call: ToolCall, context: ToolContext) -> tuple[str, Ruling] | None:
        entries = hooks.pre_tool()
        if not entries:
            return None
        turn = _without_tasks(CURRENT_TURN.get() or Turn([], 0))
        return await run_pre_tool(entries, call, context, turn, timeout, logger)

    return decide
