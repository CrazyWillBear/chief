"""Wake-target plumbing shared by the schedule and monitor services and tools."""

from collections.abc import Awaitable, Callable, Sequence
from typing import Any, Literal

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from chief.agent.squad_link import NoSquads, SquadLink
from chief.persistence.db import SessionFactory
from chief.persistence.models import (
    MonitorRow,
    ScheduleRow,
    Stored,
    WakeRow,
    stored_words,
)
from chief.persistence.store import MessageStore
from chief.tools import ToolContext

#: How a retarget went; ``"command"`` is a schedule that wakes no session,
#: ``"fresh-self"`` a fresh schedule aimed at the calling thread, ``"shielded"`` one
#: aimed at a guarded session, ``"changed"`` a row that is not what the owner was shown.
RetargetStatus = Literal[
    "ok", "missing", "command", "unknown-target", "fresh-self", "shielded", "changed"
]

#: Re-points row ``id`` to ``target`` (or the default channel and thread) if it is still
#: what the last argument says, returning the status and the new wake thread (empty
#: unless ``"ok"``).
Retarget = Callable[
    [int, str | None, str, str, Stored | None], Awaitable[tuple[RetargetStatus, str]]
]

COMMAND_TARGET_ERROR = (
    "error: a command schedule wakes no session, so target_session does not apply"
)

#: A fresh schedule wipes its target every fire, so it may never aim at the
#: conversation that set it up (explicitly or by defaulting to it).
FRESH_SELF_ERROR = (
    "error: fresh needs an explicit target_session other than this thread"
)


def shielded_error(thread_key: str | None) -> str:
    """Refuse a fresh schedule that would wipe a guarded session at every fire.

    Args:
        thread_key: The guarded session.
    """
    return (
        f"error: {thread_key} is guarded, so a fresh schedule can't clear it; aim it "
        f"at another session, or ask the owner to unguard {thread_key} with "
        "/session unguard"
    )


#: The squad rules, read per call: the service is attached after the tools exist.
Squads = Callable[[], SquadLink]


def unknown_session(target: str | None) -> str:
    """Reply for a target naming no existing session.

    Args:
        target: The rejected target.

    Returns:
        The tool's error reply.
    """
    return f"error: no such session '{target}'"


async def find_row[R: (MonitorRow, ScheduleRow)](
    factory: SessionFactory, model: type[R], row_id: int
) -> R | None:
    """Load one row by id, enabled or not.

    Args:
        factory: Database session factory.
        model: The row's table.
        row_id: The row to load.
    """
    async with factory() as db:
        return await db.get(model, row_id)


async def repoint(
    db: AsyncSession,
    store: MessageStore,
    row: WakeRow | None,
    target: str | None,
    default_channel: str,
    default_thread: str,
    stored: Stored | None = None,
    description: str | None = None,
) -> tuple[RetargetStatus, str]:
    """Point ``row``'s wake at ``target`` and commit.

    The target is resolved only after the row is found, so a rejected
    retarget writes nothing.

    Args:
        db: The session ``row`` was loaded in.
        store: Resolves the target to a known session.
        row: The row to re-point; None if it does not exist.
        target: Thread key of the session to wake; None for the default.
        default_channel: Channel used when ``target`` is None.
        default_thread: Thread used when ``target`` is None.
        stored: What the owner was shown the row holds; None when no card was needed.
        description: What the row is for from now on; None keeps it.

    Returns:
        The status and the new wake thread (empty unless ``"ok"``).
    """
    if row is None:
        return "missing", ""
    resolved = await store.resolve_wake_target(target, default_channel, default_thread)
    if resolved is None:
        return "unknown-target", ""
    if stored is not None:
        # Read again as late as can be: the row may have changed since it was loaded.
        there = await db.get(type(row), row.id, populate_existing=True)
        if there is None or stored != stored_words(row):
            return "changed", ""
    if description is not None:
        row.description = description  # after the re-read, which would drop it
    row.wake_channel, row.wake_thread = resolved
    await db.commit()
    return "ok", resolved[1]


async def delete_row(
    factory: SessionFactory, model: type[WakeRow], row_id: int
) -> bool:
    """Delete one row by id.

    Args:
        factory: Database session factory.
        model: The row's table.
        row_id: The row to delete.

    Returns:
        True if it existed.
    """
    async with factory() as db:
        row = await db.get(model, row_id)
        if row is None:
            return False
        await db.delete(row)
        await db.commit()
        return True


async def waking(
    factory: SessionFactory, model: type[WakeRow], thread_key: str
) -> list[int]:
    """List the rows that wake a session.

    Args:
        factory: Database session factory.
        model: The rows' table.
        thread_key: The session.

    Returns:
        Their ids. A command schedule is left out: it wakes no session.
    """
    query = select(model.id).where(model.wake_thread == thread_key)
    if model is ScheduleRow:
        query = query.where(ScheduleRow.command.is_(None))
    async with factory() as db:
        return list(await db.scalars(query))


async def retarget_reply(
    noun: str,
    context: ToolContext | None,
    row_id: Any,
    target: str | None,
    retarget: Retarget,
    squads: Squads = NoSquads,
    wipes: bool = False,
    stored: Stored | None = None,
) -> str:
    """Run a tool's retarget action and phrase the result.

    Args:
        noun: What the tool manages, ``"schedule"`` or ``"monitor"``.
        context: The calling session; the default wake target.
        row_id: The id the model passed, unchecked.
        target: Thread key of the session to wake; None for the caller's.
        retarget: The service's retarget.
        squads: The squad rules on who may wake whom.
        wipes: Whether the row erases its target's transcript when it fires.
        stored: What the owner's card showed the row holds, if there was one.

    Returns:
        The tool's reply.
    """
    if context is None:
        return "error: retarget needs a session context"
    if not isinstance(row_id, int):
        return f"error: retarget needs {noun}_id"
    if target and (
        problem := await squads().reach_problem(context.thread_key, target, wipes=wipes)
    ):
        return f"error: {problem}"
    status, wake_thread = await retarget(
        row_id, target, context.channel, context.thread_key, stored
    )
    if status == "missing":
        return f"error: no such {noun}"
    if status == "changed":
        return (
            f"error: {noun} #{row_id} changed since the owner was asked, so it was not "
            "moved"
        )
    if status == "command":
        return COMMAND_TARGET_ERROR
    if status == "fresh-self":
        return FRESH_SELF_ERROR
    if status == "shielded":
        return shielded_error(target)
    if status == "unknown-target":
        return unknown_session(target)
    return f"{noun} #{row_id} now wakes {wake_thread}"


def own_rows[R: (MonitorRow, ScheduleRow)](
    rows: Sequence[R], context: ToolContext | None, squads: Squads
) -> list[R]:
    """Keep the rows a session may see: all, but a cut-off member only its own.

    Args:
        rows: Schedules or monitors.
        context: The calling session.
        squads: The squad rules.
    """
    if context is None or not squads().cut_off(context.thread_key):
        return list(rows)
    return [row for row in rows if row.wake_thread == context.thread_key]


def closed_row[R: (MonitorRow, ScheduleRow)](
    noun: str,
    rows: Sequence[R],
    row_id: Any,
    context: ToolContext | None,
    squads: Squads,
) -> str | None:
    """Answer a cut-off member naming a row not its own as if there were none.

    Args:
        noun: What the tool manages, ``"schedule"`` or ``"monitor"``.
        rows: Every row of that kind.
        row_id: The id the model passed, unchecked.
        context: The calling session.
        squads: The squad rules.

    Returns:
        The refusal; None when the caller may act on the id.
    """
    if context is None or not squads().cut_off(context.thread_key):
        return None
    if any(row.id == row_id for row in own_rows(rows, context, squads)):
        return None
    return f"error: no such {noun}"


async def delete_reply(
    noun: str, row_id: Any, delete: Callable[[int], Awaitable[bool]]
) -> str:
    """Run a tool's delete action and phrase the result.

    Args:
        noun: What the tool manages, ``"schedule"`` or ``"monitor"``.
        row_id: The id the model passed, unchecked.
        delete: The service's delete.

    Returns:
        The tool's reply.
    """
    if not isinstance(row_id, int):
        return f"error: delete needs {noun}_id"
    if await delete(row_id):
        return f"{noun} #{row_id} deleted"
    return f"error: no such {noun}"
