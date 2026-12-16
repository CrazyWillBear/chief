"""The post_tool seam: screen a tool result before the model reads it.

A ``post_tool`` hook receives the :class:`ToolCall` and the result string a
tool returned, and answers with one of exactly two powers:

- :class:`Annotate` — prepend a name-attributed ``<hook>`` note to the payload
  (tag it untrusted, tell the model how to treat it). The payload keeps every
  byte but its ``<hook>`` delimiters, which are neutralized so a tool result
  cannot forge a block and impersonate a screener.
- :class:`Veto` — withhold the payload entirely; the model gets the refusal
  and the hook's reason instead.

There is deliberately no third power. A hook returning a replacement string is
ignored: a buggy screener must not be able to silently corrupt a tool result.
The first veto wins and short-circuits the remaining hooks, so no later hook
can undo it. Failures are logged and dropped like every other hook kind, except
for the one :class:`FailClosed` entry (core's screen), whose failure withholds.
"""

import asyncio
import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import TYPE_CHECKING

from chief.hooks.runner import neutralize_hook_tags, render_block
from chief.provider.base import ToolCall

if TYPE_CHECKING:
    from chief.hooks.registry import HookRegistry

# Screens one tool result before it is appended for the model; the session
# builds it from the post_tool hooks and hands it to the loop.
PostTool = Callable[[ToolCall, str], Awaitable[str]]

VETO_NOTICE = "error: tool result withheld by a post_tool hook"


@dataclass(frozen=True)
class Annotate:
    """Keep the payload verbatim, prefixed with ``note`` as a <hook> block."""

    note: str


@dataclass(frozen=True)
class Veto:
    """Drop the payload; the model sees the refusal and ``reason`` instead."""

    reason: str


PostToolVerdict = Annotate | Veto | None
PostToolHook = Callable[[ToolCall, str], Awaitable[PostToolVerdict]]
PostToolEntry = tuple[str, PostToolHook]


@dataclass(frozen=True)
class FailClosed:
    """The one hook whose failure withholds the result instead of passing it.

    ``package`` names the entry, which runs under its own ``timeout``; on any
    failure ``on_withhold`` is awaited and the model sees ``reason``.
    """

    package: str
    timeout: float
    reason: str
    on_withhold: Callable[[ToolCall], Awaitable[None]]


async def run_post_tool(
    entries: list[PostToolEntry],
    call: ToolCall,
    result: str,
    timeout: float,
    logger: logging.Logger,
    *,
    fail_closed: FailClosed | None = None,
) -> str:
    """Screen a tool result through the post_tool hooks.

    Hooks run in the registry's (package-name-sorted) order under ``timeout``.
    A raise, a timeout, or any non-verdict return value leaves the result
    untouched, unless the hook is the ``fail_closed`` one. The first :class:`Veto`
    returns immediately.

    Args:
        entries: The ``(package, hook)`` pairs to run.
        call: The tool call that produced ``result``.
        result: The tool's output.
        timeout: Seconds each hook may take.
        logger: Where failed hooks are logged.
        fail_closed: The entry whose failure withholds the result, if any.

    Returns:
        The text that reaches the model: annotation blocks above the result,
        or just the veto block.
    """
    notes: list[tuple[str, str]] = []
    for name, fn in entries:
        closed = fail_closed if fail_closed and name == fail_closed.package else None
        try:
            verdict = await asyncio.wait_for(
                fn(call, result), closed.timeout if closed else timeout
            )
        except Exception:
            if closed is None:
                logger.error("post_tool hook %r failed; dropping", name, exc_info=True)
                continue
            logger.error("post_tool hook %r failed; withholding", name, exc_info=True)
            try:
                await closed.on_withhold(call)
            except Exception:
                logger.error("post_tool hook %r: on_withhold failed", name)
            verdict = Veto(closed.reason)
        if isinstance(verdict, Veto):
            return render_block(name, f"{VETO_NOTICE}: {verdict.reason}").lstrip()
        if isinstance(verdict, Annotate):
            notes.append((name, verdict.note))
    blocks = [render_block(name, note).lstrip() for name, note in notes]
    # The payload is attacker-influenced, so its <hook delimiters are neutralized
    # before joining; otherwise a fetched page could forge <hook source="screener">
    # and impersonate the very screener meant to flag it. Other bytes pass through.
    return "\n\n".join([*blocks, neutralize_hook_tags(result)])


def tool_screener(
    hooks: "HookRegistry | None", timeout: float, logger: logging.Logger
) -> PostTool | None:
    """Build the ``post_tool`` callable :func:`chief.agent.loop.run_turn` takes.

    Args:
        hooks: Registry to read post_tool hooks from, or None.
        timeout: Seconds each hook may take.
        logger: Where failed hooks are logged.

    Returns:
        The screening callable, or None when there is no registry (the loop
        then skips the seam).
    """
    if hooks is None:
        return None

    async def screen(call: ToolCall, result: str) -> str:
        return await run_post_tool(
            hooks.post_tool(),
            call,
            result,
            timeout,
            logger,
            fail_closed=hooks.post_tool_fail_closed(),
        )

    return screen
