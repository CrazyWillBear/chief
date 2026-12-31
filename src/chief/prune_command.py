"""``/prune``: delete the web scratch buffers."""

from chief.agent.manager import SessionManager
from chief.agent.squad_link import DeleteRefusedError
from chief.agent.wipe import ShieldedError
from chief.owner import deletable


async def prune(manager: SessionManager, *, end_schedules: bool = False) -> str:
    """Delete the web scratch buffers, keeping real channels, squads and guarded ones.

    A buffer with schedules is kept too, and named, unless ``end_schedules``
    says to end them with it.

    Args:
        manager: Session manager that lists and deletes the threads.
        end_schedules: Whether buffers with schedules are deleted too.

    Returns:
        How many were deleted, skipped mid-turn, and kept in squads, guarded or
        holding schedules.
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
        if not end_schedules and (ending := await manager.ending_note([thread])):
            notes.append(ending)
            continue
        try:
            deleted = await manager.delete(thread)
        except DeleteRefusedError:  # it began leading a squad just now
            kept += 1
            continue
        except ShieldedError:
            shielded += 1
            continue
        pruned += deleted
        skipped += not deleted
    reply = f"pruned {pruned} web buffer(s)"
    if skipped:
        reply += f", skipped {skipped} mid-turn"
    if kept:
        reply += f", kept {kept} in squads"
    if shielded:
        reply += f", kept {shielded} guarded"
    if notes:
        reply += f", kept {len(notes)} with schedules\n" + "\n".join(notes)
        reply += "\nTo delete them too, ending their schedules: /prune --end-schedules"
    return reply
