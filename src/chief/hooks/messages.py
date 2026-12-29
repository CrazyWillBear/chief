"""The turn's context-hook output as user-role messages, saved or ephemeral.

Each ``pre_turn`` / ``session_start`` block goes into one of two messages by
its hook's ``preserve_message`` flag; the session stores the saved one and
sends the ephemeral one, which chief's own block opens, this turn only. Neither is
ever in the system message.
"""

import logging
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from chief.hooks.context import TurnContext
from chief.hooks.runner import HOOK_HEADER, render_block, run_context_hooks
from chief.provider.images import HOOK_KEY, INJECTED_KEY

if TYPE_CHECKING:
    from chief.hooks.registry import ContextHook, HookRegistry


@dataclass(frozen=True)
class HookMessages:
    """One turn's context-hook output, split by each hook's ``preserve_message``.

    Attributes:
        saved: The preserved blocks as one user-role message the session
            stores into the transcript, or None.
        ephemeral: The rest as one user-role message sent this turn only,
            or None.
    """

    saved: dict[str, Any] | None
    ephemeral: dict[str, Any] | None


async def assemble_hook_messages(
    *,
    hooks: "HookRegistry | None",
    turn: TurnContext,
    first_turn: bool,
    timeout: float,
    logger: logging.Logger,
    own: str = "",
) -> HookMessages:
    """Run the turn's context hooks into a saved and an ephemeral message.

    ``pre_turn`` hooks run every turn, ``session_start`` hooks only when
    ``first_turn``. Each hook's block goes to the saved or the ephemeral
    message by its ``preserve_message`` flag. Both are user-role, because the
    Anthropic wire hoists every system message to the front, and both are
    marked injected so neither counts as the message that starts a turn
    (``provider.images.loadable``). Both are marked :data:`HOOK_KEY`, so a
    transcript view can tell them from the owner's words and ``for_model``
    leaves their tags alone.

    Args:
        hooks: Registry of context hooks, or None for no blocks.
        turn: Forwarded to every hook.
        first_turn: Whether to also run the session_start hooks.
        timeout: Seconds each hook may take.
        logger: Where failed hooks are logged.
        own: Chief's own block, which opens the ephemeral message; empty for none.

    Returns:
        The two messages, each None when nothing of its kind was contributed.
    """
    entries: list[ContextHook] = []
    if hooks is not None:
        entries = [*(hooks.session_start() if first_turn else []), *hooks.pre_turn()]
    saved = [entry for entry in entries if entry.preserve_message]
    ephemeral = [entry for entry in entries if not entry.preserve_message]
    return HookMessages(
        await _hook_message(saved, turn, timeout, logger),
        await _hook_message(ephemeral, turn, timeout, logger, own),
    )


async def _hook_message(
    entries: "list[ContextHook]",
    turn: TurnContext,
    timeout: float,
    logger: logging.Logger,
    own: str = "",
) -> dict[str, Any] | None:
    """Run ``entries`` into one message: ``own``, then name-sorted blocks; or None."""
    pairs = [(entry.package, entry.fn) for entry in entries]
    found = await run_context_hooks(pairs, turn, timeout, logger)
    blocks = [own] if own else []
    blocks += [
        render_block(package, text, header=HOOK_HEADER)
        for package, text in sorted(found, key=lambda block: block[0])
    ]
    if not blocks:
        return None
    content = "\n\n".join(blocks)
    return {"role": "user", "content": content, INJECTED_KEY: True, HOOK_KEY: True}
