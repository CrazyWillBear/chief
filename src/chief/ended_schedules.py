"""What a deleted chat's schedules leave behind.

A record, a note to each maker, and a notice of any that outlived their chat.
"""

import logging
from collections.abc import Awaitable, Callable, Sequence
from pathlib import Path

from chief.audit import AuditLog
from chief.cron.service import CronService
from chief.peers.envelope import CHIEF, PeerMessage, new_id
from chief.persistence.models import ScheduleRow
from chief.persistence.store import MessageStore
from chief.schedule_text import schedule_line, schedules_block

logger = logging.getLogger(__name__)

LEFT_BEHIND_TOLD = "left-behind-schedules-told"


async def schedules_ended(
    chat: str,
    rows: Sequence[ScheduleRow],
    *,
    cron: CronService,
    audit: AuditLog,
    channel: Callable[[str], Awaitable[str | None]],
    leave_note: Callable[[PeerMessage], Awaitable[None]],
) -> None:
    """Stop, record and report the schedules a deleted chat took with it.

    Args:
        chat: The chat that was deleted.
        rows: The schedules its delete ended, as the store returned them.
        cron: Forgets them and stops their running commands.
        audit: Records each one.
        channel: Looks a thread up; None once it is gone.
        leave_note: Leaves a note for a thread; it wakes nothing.
    """
    # Before any await: a command that was about to run must not start.
    cron.forget(rows)
    for row in rows:
        try:
            audit.record(
                "schedule_ended",
                schedule=row.id,
                chat=chat,
                made_by=row.made_by,
                was=schedule_line(row),
            )
        except OSError:  # the chat is deleted by now, so its caller must not fail
            logger.exception("could not audit the end of schedule %s", row.id)
    makers: dict[str, list[ScheduleRow]] = {}
    for row in rows:
        # The store has already cleared the maker of a chat it deleted.
        if row.made_by and row.made_by != chat:
            makers.setdefault(row.made_by, []).append(row)
    for maker, made in makers.items():
        try:
            if await channel(maker) is None:
                continue
            text = schedules_block(
                f"{chat} was deleted, so the schedules you made for it ended:", made
            )
            await leave_note(PeerMessage(new_id(), CHIEF, maker, text))
        except Exception:
            logger.exception("could not tell %s its schedules ended", maker)


async def name_left_behind(
    marker: Path,
    store: MessageStore,
    post: Callable[[str], Awaitable[bool]],
) -> None:
    """Tell the owner once about schedules that still run for a chat that is gone.

    Nothing is deleted: the owner ends one by asking chief. ``marker`` keeps the ids
    already told, so each schedule is named once; a notice that could not be recorded
    adds none, so the next boot tries again.

    Args:
        marker: The file listing the schedule ids the owner has been told of.
        store: Finds the schedules left behind.
        post: Records one notice for the owner; False when it could not.
    """
    try:
        told = set(marker.read_text().split())
    except FileNotFoundError:
        told = set()
    new = [row for row in await store.left_behind() if str(row.id) not in told]
    if not new:
        return
    text = schedules_block(
        "These schedules still run, but the chat each was made for is gone. Each "
        "wakes that chat anew, or runs its command without that chat's rights. "
        "None was deleted; to end one, ask chief to delete it by its number:",
        new,
        limit=None,
    )
    if not await post(text):
        return
    try:
        marker.write_text("\n".join(told | {str(row.id) for row in new}))
    except OSError:
        logger.warning("could not save %s; may repeat the notice", marker)
