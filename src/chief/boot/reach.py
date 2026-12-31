"""Which files each chat's file tools reach, by its ``files`` permission."""

import asyncio
from collections.abc import Awaitable, Callable, Sequence
from pathlib import Path

from chief.agent.squad_link import SquadLink
from chief.gate import Outside
from chief.gate_rules import CoreRules
from chief.permissions import Permissions
from chief.persistence.session_dirs import session_dir
from chief.policy import Audience
from chief.provider.base import ToolCall
from chief.squads.shared import own_shared_dir
from chief.tools import ToolContext
from chief.tools.files import PROC, Confine, Reach
from chief.tools.nofollow import real_path


def file_reach(
    root: Path,
    permissions: Callable[[str, str], Permissions],
    audience: Audience,
    squads: Callable[[], SquadLink],
    closed: Sequence[Path] = (),
    private: Callable[[], Sequence[Path]] = tuple,
) -> Confine:
    """Build the answer to what a call's chat reaches, read anew at each call.

    Args:
        root: The instance dir.
        permissions: What a ``(channel, thread)`` may reach now.
        audience: Whether a ``(channel, thread)`` is the owner's alone.
        squads: The sessions' squads, attached after the tools are.
        closed: Folders a chat with other people never writes in, ``secrets/`` and
            the blocked paths among them.
        private: Lists what a chat with other people neither reads nor writes,
            asked at each of its calls.
    """
    shut = (*closed, PROC)

    async def reach(context: ToolContext | None) -> Reach:
        if context is None:
            raise PermissionError("file tools need to know which chat is calling")
        thread = context.thread_key
        guests = not audience(context.channel, thread)
        anywhere = permissions(context.channel, thread).files == "any"
        if anywhere and not guests:
            return Reach()
        own = [real_path(root) / session_dir(thread)]
        if worktree := await squads().worktree(thread, leading=not guests):
            own.append(worktree)
        seat = await squads().seat(thread)
        shared = () if seat is None else (own_shared_dir(seat),)
        # The owner's sessions write their squad's folder; other people's never do.
        if not guests and not squads().cut_off(thread):
            own.extend(shared)
        folders = tuple(await asyncio.to_thread(private)) if guests else ()
        return Reach(tuple(own), anywhere, guests, shut, folders, shared)

    return reach


def write_rules(
    reach: Confine, rules: CoreRules
) -> tuple[Callable[[ToolCall, ToolContext], Awaitable[str | None]], Outside]:
    """Build what the gate asks about a file write.

    Args:
        reach: Says what a call's chat reaches.
        rules: Names the file a call writes.

    Returns:
        Why a write is refused, asked before any card as a yes would change nothing;
        and the file a write outside the chat's own folders changes, where other
        people write.
    """

    async def beyond(call: ToolCall, context: ToolContext) -> str | None:
        target = rules.target(call)
        if target is None:
            return None
        return (await reach(context)).write_refusal(real_path(target))

    async def outside(call: ToolCall, context: ToolContext) -> Path | None:
        target = rules.target(call)
        if target is None:
            return None
        chat = await reach(context)
        return target if chat.guests and not chat.is_own(target) else None

    return beyond, outside
