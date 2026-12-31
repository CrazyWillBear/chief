"""Which schedules belong to a chat: what its delete ends, and what is left behind."""

from datetime import datetime

from sqlalchemy import Select, or_, select

from chief.persistence.mail import MailStore
from chief.persistence.models import NO_COMMAND, ScheduleRow, SessionRow

#: What the owner or agent is told; the page asks anew on it (``buffers.js``).
SCHEDULES_CHANGED = "the schedules changed since they were listed"


class SchedulesChangedError(Exception):
    """A delete was asked for with other schedules listed than it would take."""

    def __init__(self) -> None:
        """Say so, as :data:`SCHEDULES_CHANGED`."""
        super().__init__(SCHEDULES_CHANGED)


# A command schedule is its chat's only if the chat is at least as old as it: a
# chat made later under the same name must not inherit the command.
_OWN_CHAT = SessionRow.created_at <= ScheduleRow.created_at


def _owned_schedules() -> Select[tuple[ScheduleRow]]:
    """The schedules that belong to a chat that exists.

    Those are the ones that wake it, and its own commands.
    """
    return (
        select(ScheduleRow)
        .join(SessionRow, SessionRow.thread_key == ScheduleRow.wake_thread)
        .where(or_(NO_COMMAND, _OWN_CHAT))
    )


def schedules_query(thread_key: str) -> Select[tuple[ScheduleRow]]:
    """The schedules a chat's delete ends: those that wake it, and its own commands."""
    return (
        _owned_schedules()
        .where(ScheduleRow.wake_thread == thread_key)
        .order_by(ScheduleRow.id)
    )


class ChatScheduleStore(MailStore):
    """Reads of the schedules tied to chats."""

    async def schedules_of(self, thread_key: str) -> list[ScheduleRow]:
        """List the schedules a chat's delete would end.

        Args:
            thread_key: The chat's key.

        Returns:
            Those schedules in id order; none for a chat with no row.
        """
        async with self._factory() as db:
            return list(await db.scalars(schedules_query(thread_key)))

    async def left_behind(self) -> list[ScheduleRow]:
        """List the schedules whose chat is gone; a delete would have ended them.

        Such a schedule is left by a delete from before schedules ended with their
        chat, or is a command made under a chat since deleted. It still runs. A
        command the owner kept at a delete is not left behind: it was chosen.

        Returns:
            Those schedules in id order.
        """
        owned = _owned_schedules().with_only_columns(ScheduleRow.id)
        async with self._factory() as db:
            return list(
                await db.scalars(
                    select(ScheduleRow)
                    .where(ScheduleRow.id.not_in(owned), ScheduleRow.kept.is_not(True))
                    .order_by(ScheduleRow.id)
                )
            )

    async def chat_behind(self, thread_key: str, at: datetime) -> str | None:
        """Find a chat by its key, if the chat existed at ``at``.

        Args:
            thread_key: The chat's key.
            at: The moment; a chat created after it is a newer chat by that name.

        Returns:
            The key, or None when there is no such chat or it is newer.
        """
        async with self._factory() as db:
            key: str | None = await db.scalar(
                select(SessionRow.thread_key).where(
                    SessionRow.thread_key == thread_key, SessionRow.created_at <= at
                )
            )
        return key
