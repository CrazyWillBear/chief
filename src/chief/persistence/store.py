"""Message store: per-thread transcripts, over the mail that enters them."""

from datetime import UTC, datetime
from typing import Any

from sqlalchemy import Select, delete, func, or_, select, update

from chief.persistence.mail import MailStore, forget_read, mark_read
from chief.persistence.membership import leave
from chief.persistence.models import (
    FinishedSessionRow,
    MessageRow,
    OpenCardRow,
    PeerMessageRow,
    ScheduleRow,
    SessionRow,
)
from chief.provider.base import SENDER_KEY
from chief.provider.images import CARD_ID_KEY, MAIL_ID_KEY, SENT_AT_KEY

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
        .where(or_(ScheduleRow.command.is_(None), _OWN_CHAT))
    )


def _schedules_of(thread_key: str) -> Select[tuple[ScheduleRow]]:
    """The schedules a chat's delete ends: those that wake it, and its own commands."""
    return (
        _owned_schedules()
        .where(ScheduleRow.wake_thread == thread_key)
        .order_by(ScheduleRow.id)
    )


class MessageStore(MailStore):
    """Reads and writes session transcripts, one commit per operation."""

    async def ensure_session(
        self,
        thread_key: str,
        channel: str,
        stream_policy: dict[str, Any] | None = None,
    ) -> bool:
        """Create the session row if this thread has never been seen.

        Args:
            thread_key: The thread's key.
            channel: The thread's origin channel.
            stream_policy: Seeds the per-thread override at creation only; an
                existing row keeps whatever policy it already has.

        Returns:
            True when a new row was created, False when the thread already
            existed (so a caller can tell the agent its policy was not applied).
        """
        async with self._factory() as db:
            if await db.get(SessionRow, thread_key) is None:
                owner = self._owner_thread(channel, thread_key) or None
                db.add(
                    SessionRow(
                        thread_key=thread_key,
                        channel=channel,
                        stream_policy=stream_policy,
                        shielded=owner,
                        verified=owner,
                        # The epoch: a new chat is unread from its first message.
                        read_to=datetime.fromtimestamp(0, UTC),
                    )
                )
                await db.commit()
                return True
            return False

    async def has_sessions(self) -> bool:
        """Report whether any thread has ever existed; False means a fresh install."""
        async with self._factory() as db:
            row = await db.scalar(select(SessionRow.thread_key).limit(1))
            return row is not None

    async def list_sessions(self) -> list[dict[str, Any]]:
        """List every thread with its channel, message count and activity.

        Returns:
            One dict per thread, newest activity first; a thread with no
            messages yet falls back to its creation time so it still sorts.
        """
        async with self._factory() as db:
            rows = await db.execute(
                select(
                    SessionRow.thread_key,
                    SessionRow.channel,
                    SessionRow.created_at,
                    SessionRow.shielded,
                    SessionRow.error,
                    SessionRow.verified,
                    func.count(MessageRow.id),
                    func.max(MessageRow.created_at),
                )
                .outerjoin(MessageRow, MessageRow.thread_key == SessionRow.thread_key)
                .group_by(SessionRow.thread_key)
            )
            sessions = [
                {
                    "thread": thread_key,
                    "channel": channel,
                    "count": count,
                    "last": (last or created).isoformat(),
                    "shielded": bool(shielded),
                    "error": error,
                    "verified": bool(verified),
                }
                for (
                    thread_key,
                    channel,
                    created,
                    shielded,
                    error,
                    verified,
                    count,
                    last,
                ) in rows
            ]
        sessions.sort(key=lambda item: item["last"], reverse=True)
        return sessions

    async def resolve_wake_target(
        self, target: str | None, default_channel: str, default_thread: str
    ) -> tuple[str, str] | None:
        """Pick the (channel, thread) a monitor or schedule should wake.

        No target means the caller's own thread. A named target must already be
        a known session; its own channel is used, so the wake routes to the
        adapter that owns it.

        Args:
            target: The named wake target, if any.
            default_channel: The caller's channel, used when there is no target.
            default_thread: The caller's thread, used when there is no target.

        Returns:
            The ``(channel, thread)`` pair, or None if the target names no
            existing session.
        """
        # None lets the caller report an error rather than silently creating a
        # new (possibly external) recipient.
        if not target:
            return default_channel, default_thread
        channel = await self.channel(target)
        if channel is None:
            return None
        return channel, target

    async def append(self, thread_key: str, messages: list[dict[str, Any]]) -> None:
        """Persist new transcript entries for a thread.

        An entry read from the thread's mail or its squad's board marks that
        read in the same commit, so a crash can neither lose it nor deliver it twice.
        An approval card's outcome forgets the card's open row in that same commit,
        so a restart never tells the session of a card it has already heard.

        Args:
            thread_key: The thread's key.
            messages: The wire messages to append, in order.
        """
        async with self._factory() as db:
            for message in messages:
                db.add(MessageRow(thread_key=thread_key, message=message))
            if any(m.get(SENDER_KEY) == "owner" for m in messages):
                await db.execute(
                    update(SessionRow)
                    .where(SessionRow.thread_key == thread_key)
                    .values(owner_typed=True)
                )
            if read := [m[MAIL_ID_KEY] for m in messages if MAIL_ID_KEY in m]:
                await mark_read(db, thread_key, read)
            if closed := [m[CARD_ID_KEY] for m in messages if CARD_ID_KEY in m]:
                await db.execute(delete(OpenCardRow).where(OpenCardRow.id.in_(closed)))
            await db.commit()

    async def replace(self, thread_key: str, messages: list[dict[str, Any]]) -> None:
        """Swap a thread's whole persisted transcript in one commit.

        The messages that end the new transcript and already end the stored one
        keep their times. Each other new message (a compaction's note) takes the
        time of the last stored message it replaced, or now if it replaced none.

        Args:
            thread_key: The thread's key.
            messages: The wire messages that become the whole transcript.
        """
        async with self._factory() as db:
            stored = list(
                await db.scalars(
                    select(MessageRow)
                    .where(MessageRow.thread_key == thread_key)
                    .order_by(MessageRow.id)
                )
            )
            kept = 0
            while (
                kept < min(len(stored), len(messages))
                and stored[-1 - kept].message == messages[-1 - kept]
            ):
                kept += 1
            replaced = len(stored) - kept
            fresh = stored[replaced - 1].created_at if replaced else datetime.now(UTC)
            times = [fresh] * (len(messages) - kept) + [
                row.created_at for row in stored[replaced:]
            ]
            await db.execute(
                delete(MessageRow).where(MessageRow.thread_key == thread_key)
            )
            for message, at in zip(messages, times, strict=True):
                db.add(
                    MessageRow(thread_key=thread_key, message=message, created_at=at)
                )
            await db.commit()

    async def clear(self, thread_key: str) -> None:
        """Wipe a thread's transcript but keep its session row and unread mail.

        Args:
            thread_key: The thread's key.
        """
        async with self._factory() as db:
            await db.execute(
                delete(MessageRow).where(MessageRow.thread_key == thread_key)
            )
            # Mail already read was part of that transcript.
            await forget_read(db, thread_key)
            # The error was the last turn's, which the clear wipes too.
            await db.execute(
                update(SessionRow)
                .where(SessionRow.thread_key == thread_key)
                .values(error=None)
            )
            await db.commit()

    async def schedules_of(self, thread_key: str) -> list[ScheduleRow]:
        """List the schedules a chat's delete would end.

        Args:
            thread_key: The chat's key.

        Returns:
            Those schedules in id order; none for a chat with no row.
        """
        async with self._factory() as db:
            return list(await db.scalars(_schedules_of(thread_key)))

    async def left_behind(self) -> list[ScheduleRow]:
        """List the schedules whose chat is gone; a delete would have ended them.

        Such a schedule is left by a delete from before schedules ended with their
        chat, or is a command made under a chat since deleted. It still runs.

        Returns:
            Those schedules in id order.
        """
        owned = _owned_schedules().with_only_columns(ScheduleRow.id)
        async with self._factory() as db:
            return list(
                await db.scalars(
                    select(ScheduleRow)
                    .where(ScheduleRow.id.not_in(owned))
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

    async def delete_session(self, thread_key: str) -> list[ScheduleRow]:
        """Delete a thread's session row, transcript, mail, squad place and schedules.

        Sessions that reached the owner through it do so themselves again. The
        schedules that wake it or are its own commands end in the same commit.

        Args:
            thread_key: The thread's key.

        Returns:
            The schedules that ended, so their makers can be told.
        """
        async with self._factory() as db:
            ended = list(await db.scalars(_schedules_of(thread_key)))
            await db.execute(
                delete(ScheduleRow).where(ScheduleRow.id.in_([row.id for row in ended]))
            )
            await db.execute(
                update(ScheduleRow)
                .where(ScheduleRow.made_by == thread_key)
                .values(made_by=None)
            )
            await db.execute(
                delete(MessageRow).where(MessageRow.thread_key == thread_key)
            )
            await db.execute(
                delete(PeerMessageRow).where(PeerMessageRow.recipient == thread_key)
            )
            await db.execute(
                delete(SessionRow).where(SessionRow.thread_key == thread_key)
            )
            await db.execute(
                update(SessionRow)
                .where(SessionRow.proxy == thread_key)
                .values(proxy=None)
            )
            await db.execute(
                update(SessionRow)
                .where(SessionRow.made_by == thread_key)
                .values(made_by=None)
            )
            await leave(db, thread_key)
            await db.execute(
                delete(FinishedSessionRow).where(
                    FinishedSessionRow.thread_key == thread_key
                )
            )
            await db.commit()
        return ended

    async def last_message_at(self, thread_key: str) -> float | None:
        """Find when a thread's transcript last got a message.

        Args:
            thread_key: The thread's key.

        Returns:
            Epoch seconds of its newest message, or None when it has none.
        """
        async with self._factory() as db:
            last = await db.scalar(
                select(func.max(MessageRow.created_at)).where(
                    MessageRow.thread_key == thread_key
                )
            )
        # SQLite drops the zone; the column holds UTC.
        return None if last is None else last.replace(tzinfo=UTC).timestamp()

    async def timed_messages(
        self, thread_key: str
    ) -> list[tuple[float, dict[str, Any]]]:
        """Reload a thread's transcript with when each message was written.

        Args:
            thread_key: The thread's key.

        Returns:
            Epoch seconds and the wire message, oldest first.
        """
        async with self._factory() as db:
            rows = await db.scalars(
                select(MessageRow)
                .where(MessageRow.thread_key == thread_key)
                .order_by(MessageRow.id)
            )
            # SQLite drops the zone; the column holds UTC.
            return [
                (row.created_at.replace(tzinfo=UTC).timestamp(), dict(row.message))
                for row in rows
            ]

    async def load(self, thread_key: str) -> list[dict[str, Any]]:
        """Reload a thread's transcript in insertion order.

        Args:
            thread_key: The thread's key.

        Returns:
            The wire messages, oldest first.
        """
        async with self._factory() as db:
            rows = await db.scalars(
                select(MessageRow)
                .where(MessageRow.thread_key == thread_key)
                .order_by(MessageRow.id)
            )
            return [dict(row.message) for row in rows]

    async def unseen(self) -> dict[str, list[dict[str, Any]]]:
        """Each chat's messages newer than its read mark, oldest first.

        The result of a text to the owner counts from when it was sent, not stored.

        Returns:
            Thread key to its unread wire messages; chats with none are absent.
        """
        async with self._factory() as db:
            # A NULL mark compares false, so a chat with no mark has nothing unseen.
            rows = await db.execute(
                select(MessageRow.thread_key, MessageRow.message, SessionRow.read_to)
                .join(SessionRow, SessionRow.thread_key == MessageRow.thread_key)
                .where(MessageRow.created_at > SessionRow.read_to)
                .order_by(MessageRow.id)
            )
            unseen: dict[str, list[dict[str, Any]]] = {}
            for thread_key, message, read_to in rows:
                sent = message.get(SENT_AT_KEY)
                # SQLite drops the zone; the column holds UTC.
                if sent is not None and (
                    datetime.fromtimestamp(sent, UTC) <= read_to.replace(tzinfo=UTC)
                ):
                    continue
                unseen.setdefault(thread_key, []).append(dict(message))
            return unseen
