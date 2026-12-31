"""``/prune``: delete the web scratch buffers."""

from chief.agent.manager import SessionManager
from chief.agent.squad_link import DeleteRefusedError
from chief.agent.wipe import ShieldedError
from chief.owner import deletable
from chief.persistence.models import ScheduleRow
from chief.schedule_text import ended_note


async def prune(manager: SessionManager, *, keep_commands: bool = False) -> str:
    """Delete the web scratch buffers, keeping real channels, squads and guarded ones.

    A deleted buffer's wakes end with it, and its commands too unless
    ``keep_commands`` says to keep them. What each one ended is named.

    Args:
        manager: Session manager that lists and deletes the threads.
        keep_commands: Whether the buffers' own commands keep running.

    Returns:
        How many were deleted, skipped mid-turn, and kept in squads or guarded,
        then one note per buffer whose schedules ended.
    """
    scratch = {
        row["thread"]
        for row in await manager.list_sessions()
        if row["channel"] == "web" and deletable(row["thread"])
    }
    targets = scratch - await manager.grouped()
    pruned = skipped = shielded = 0
    kept = len(scratch) - len(targets)
    notes: list[str] = []
    for thread in targets:
        ended: list[ScheduleRow] = []
        try:
            deleted = await manager.delete(
                thread, keep_commands=keep_commands, ended=ended
            )
        except DeleteRefusedError:  # it began leading a squad just now
            kept += 1
            continue
        except ShieldedError:
            shielded += 1
            continue
        pruned += deleted
        skipped += not deleted
        if ended:
            notes.append(ended_note(thread, ended))
    reply = f"pruned {pruned} web buffer(s)"
    if skipped:
        reply += f", skipped {skipped} mid-turn"
    if kept:
        reply += f", kept {kept} in squads"
    if shielded:
        reply += f", kept {shielded} guarded"
    return "\n".join([reply, *notes])
