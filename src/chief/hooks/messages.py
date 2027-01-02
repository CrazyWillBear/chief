"""The turn's context-hook output as user-role messages, saved or ephemeral.

Each ``pre_turn`` / ``session_start`` block goes into one of two messages by
its hook's ``preserve_message`` flag; the session stores the saved one and
sends the ephemeral one this turn only. Neither is ever in the system message.
"""

import asyncio
import logging
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from chief.hooks.context import TurnContext
from chief.hooks.runner import HOOK_HEADER, render_block, run_context_hooks
from chief.provider.images import HOOK_KEY, INJECTED_KEY

if TYPE_CHECKING:
    from chief.hooks.registry import HookRegistry


@dataclass(frozen=True)
class HookMessages:
    """One turn's context-hook output, split by each hook's ``preserve_message``.

    Attributes:
        saved: The preserved blocks as one user-role message the session
            stores into the transcript, or None.
        ephemeral: The rest as one user-role message sent this turn only,
            or None.
        saved_start: Whether ``saved`` holds a session_start block.
    """

    saved: dict[str, Any] | None
    ephemeral: dict[str, Any] | None
    saved_start: bool = False


async def assemble_hook_messages(
    *,
    hooks: "HookRegistry | None",
    turn: TurnContext,
    first_turn: bool,
    start_saved: bool = False,
    timeout: float,
    logger: logging.Logger,
) -> HookMessages:
    """Run the turn's context hooks into a saved and an ephemeral message.

    ``pre_turn`` hooks run every turn, ``session_start`` hooks only when
    ``first_turn``; all of them run side by side. Each hook's block goes to the
    saved or the ephemeral message by its ``preserve_message`` flag. Both are user-role, because the
    Anthropic wire hoists every system message to the front, and both are
    marked injected so neither counts as the message that starts a turn
    (``provider.images.loadable``). Both are marked :data:`HOOK_KEY`, so a
    transcript view can tell them from the owner's words and ``for_model``
    leaves their tags alone.

    Args:
        hooks: Registry of context hooks, or None for no blocks.
        turn: Forwarded to every hook.
        first_turn: Whether to also run the session_start hooks.
        start_saved: A turn that then failed already saved a session_start block,
            so the preserved session_start hooks are not run again.
        timeout: Seconds each hook may take.
        logger: Where failed hooks are logged.

    Returns:
        The two messages, each None when no hook of its kind contributed.
    """
    if hooks is None:
        return HookMessages(None, None)
    starting = hooks.session_start() if first_turn else []
    every = hooks.pre_turn()
    # Three groups, not two, to know whether a session_start block is saved.
    start, pre, ephemeral = await asyncio.gather(
        *(
            run_context_hooks(group, turn, timeout, logger)
            for group in (
                [e for e in starting if e.preserve_message and not start_saved],
                [e for e in every if e.preserve_message],
                [e for e in [*starting, *every] if not e.preserve_message],
            )
        )
    )
    return HookMessages(
        _hook_message([*start, *pre]), _hook_message(ephemeral), bool(start)
    )


def _hook_message(blocks: list[tuple[str, str]]) -> dict[str, Any] | None:
    """Join ``blocks`` into one message of name-sorted blocks, or None."""
    if not blocks:
        return None
    content = "\n\n".join(
        render_block(package, text, header=HOOK_HEADER)
        for package, text in sorted(blocks, key=lambda block: block[0])
    )
    return {"role": "user", "content": content, INJECTED_KEY: True, HOOK_KEY: True}
