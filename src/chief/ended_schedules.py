"""What a deleted chat's schedules leave behind: a record, and a note to each maker."""

import logging
from collections.abc import Awaitable, Callable, Sequence

from chief.audit import AuditLog
from chief.cron.service import CronService
from chief.peers.envelope import CHIEF, PeerMessage, new_id
from chief.persistence.models import ScheduleRow
from chief.schedule_text import schedules_block

logger = logging.getLogger(__name__)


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
        audit.record("schedule_ended", schedule=row.id, chat=chat, made_by=row.made_by)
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
