"""Packages and a chat being set up: a line on its card, and word once it is ready."""

import asyncio
import logging
from collections.abc import Awaitable, Callable, Collection
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from chief.hooks.registry import HookRegistry

#: Told ``(thread_key, name, is_group)`` once a chat with others is set up.
ChatReadyHook = Callable[[str, str, bool], Awaitable[None]]
#: Asked ``(thread_key, name, is_group, maker_thread)`` for a line on the owner's card;
#: ``maker_thread`` is the calling thread, None when the chat is there already.
ChatCardHook = Callable[[str, str, bool, str | None], Awaitable[str | None]]
#: Asked ``(thread_key)`` which MCP tools a chat with others gets on top of its lists.
#: Asked on every model call, so it must be quick.
ChatToolsHook = Callable[[str], Collection[str]]


async def tell_chat_ready(
    hooks: "HookRegistry",
    timeout: float,
    logger: logging.Logger,
    thread_key: str,
    name: str,
    is_group: bool,
) -> list[str]:
    """Tell every package that a chat with others is set up.

    Args:
        hooks: Registry to read ``chat_ready`` hooks from.
        timeout: Seconds each hook may take.
        logger: Where failed hooks are logged; a failed one does not stop the rest.
        thread_key: The chat's thread.
        name: The display name of the person or group.
        is_group: Whether it is a group.

    Returns:
        The packages whose hook failed.
    """
    failed = []
    for package, fn in hooks.chat_ready():
        try:
            await asyncio.wait_for(fn(thread_key, name, is_group), timeout)
        except Exception:
            logger.error("chat_ready hook %r failed", package, exc_info=True)
            failed.append(package)
    return failed


async def chat_card_lines(
    hooks: "HookRegistry",
    timeout: float,
    logger: logging.Logger,
    thread_key: str,
    name: str,
    is_group: bool,
    maker_thread: str | None,
) -> list[str]:
    """Collect the lines packages add to the card that sets a chat up.

    Args:
        hooks: Registry to read ``chat_card`` hooks from.
        timeout: Seconds each hook may take.
        logger: Where failed hooks are logged; the card says which failed.
        thread_key: The chat's thread.
        name: The display name of the person or group.
        is_group: Whether it is a group.
        maker_thread: The calling thread, whose settings the new chat copies; None
            when the chat is there already and copies none.

    Returns:
        One line per package with something to say, led by the package's name.
    """
    lines = []
    for package, fn in hooks.chat_card():
        try:
            asked = fn(thread_key, name, is_group, maker_thread)
            said = await asyncio.wait_for(asked, timeout)
            # Squashed, so a package's text can't pass for more of the card.
            line = " ".join(said.split()) if said is not None else ""
        except Exception:
            logger.error("chat_card hook %r failed", package, exc_info=True)
            line = "could not say what it will do"
        if line:
            lines.append(f"{package}: {line}")
    return lines
