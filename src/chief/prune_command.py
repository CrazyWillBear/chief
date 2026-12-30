"""``/prune``: delete the web scratch buffers."""

from chief.agent.manager import SessionManager
from chief.agent.squad_link import DeleteRefusedError
from chief.agent.wipe import ShieldedError


async def prune(manager: SessionManager) -> str:
    """Delete the web scratch buffers, keeping real channels, squads and guarded ones.

    Args:
        manager: Session manager that lists and deletes the threads.

    Returns:
        How many were deleted, skipped mid-turn, and kept in squads or guarded.
    """
    scratch = {
        row["thread"]
        for row in await manager.list_sessions()
        if row["channel"] == "web" and row["thread"] != "web:main"
    }
    targets = scratch - await manager.grouped()
    pruned = skipped = shielded = 0
    kept = len(scratch) - len(targets)
    for thread in targets:
        try:
            deleted = await manager.delete(thread)
        except DeleteRefusedError:  # it began leading a squad just now
            kept += 1
            continue
        except ShieldedError:  # a sweep spares what the owner may delete by hand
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
    return reply
