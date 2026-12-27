"""Message store: per-thread transcripts and the mail sessions send each other."""

import time
from datetime import UTC
from typing import Any

from sqlalchemy import ColumnElement, delete, func, literal_column, select, update

from chief.persistence.models import (
    MessageRow,
    PeerMessageRow,
    SessionRow,
    SquadMemberRow,
)
from chief.persistence.settings import SessionSettings
from chief.persistence.squads import leave
from chief.provider.images import MAIL_ID_KEY


def _unread_by(thread_key: str) -> tuple[ColumnElement[bool], ColumnElement[bool]]:
    """Match the mail a thread has not read yet."""
    return (
        PeerMessageRow.recipient == thread_key,
        PeerMessageRow.delivered_at.is_(None),
    )


class MessageStore(SessionSettings):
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
                db.add(
                    SessionRow(
                        thread_key=thread_key,
                        channel=channel,
                        stream_policy=stream_policy,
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
                }
                for thread_key, channel, created, count, last in rows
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

        An entry read from the thread's mail marks that mail delivered in the
        same commit, so a crash can neither lose it nor deliver it twice.

        Args:
            thread_key: The thread's key.
            messages: The wire messages to append, in order.
        """
        async with self._factory() as db:
            for message in messages:
                db.add(MessageRow(thread_key=thread_key, message=message))
            if read := [m[MAIL_ID_KEY] for m in messages if MAIL_ID_KEY in m]:
                await db.execute(
                    update(PeerMessageRow)
                    .where(PeerMessageRow.id.in_(read), *_unread_by(thread_key))
                    .values(delivered_at=time.time())
                )
            await db.commit()

    async def save_mail(self, mail: PeerMessageRow) -> None:
        """Save a message to a session, unread.

        Args:
            mail: The message row.
        """
        async with self._factory() as db:
            db.add(mail)
            await db.commit()

    async def unread_mail(self, thread_key: str) -> list[PeerMessageRow]:
        """List the messages a thread has not read yet.

        Args:
            thread_key: The receiving thread's key.

        Returns:
            The rows, oldest first.
        """
        async with self._factory() as db:
            rows = await db.scalars(
                select(PeerMessageRow)
                .where(*_unread_by(thread_key))
                .order_by(PeerMessageRow.created_at, literal_column("rowid"))
            )
            return list(rows)

    async def read_mail(
        self, thread_key: str, label: str, limit: int
    ) -> list[PeerMessageRow]:
        """List the last messages with one sender label that a thread has read.

        Compaction does not touch them; ``clear`` deletes them.

        Args:
            thread_key: The receiving thread's key.
            label: The sender label (``provider.base.SENDER_KEY``).
            limit: How many to return at most.

        Returns:
            The rows, oldest first.
        """
        async with self._factory() as db:
            rows = await db.scalars(
                select(PeerMessageRow)
                .where(
                    PeerMessageRow.recipient == thread_key,
                    PeerMessageRow.sender_label == label,
                    PeerMessageRow.delivered_at.is_not(None),
                )
                .order_by(
                    PeerMessageRow.created_at.desc(), literal_column("rowid").desc()
                )
                .limit(limit)
            )
            return list(rows)[::-1]

    async def unread_threads(self) -> list[tuple[str, str]]:
        """List the existing threads that have unread mail.

        Returns:
            One ``(thread_key, channel)`` pair per thread.
        """
        async with self._factory() as db:
            rows = await db.execute(
                select(SessionRow.thread_key, SessionRow.channel)
                .join(PeerMessageRow, PeerMessageRow.recipient == SessionRow.thread_key)
                .where(PeerMessageRow.delivered_at.is_(None))
                .distinct()
            )
            return [(thread_key, channel) for thread_key, channel in rows]

    async def owes_report(self, member: str, leader: str, report_as: str) -> bool:
        """Report whether a squad member owes its leader a stop notice.

        It does when the member has read the leader's mail since the leader last
        heard from it (a message or a notice under ``report_as``) and since it
        joined the squad.

        Args:
            member: The member's thread key.
            leader: The squad leader's thread key.
            report_as: The sender a notice for this stop would carry.

        Returns:
            True when a notice is owed.
        """
        async with self._factory() as db:
            read = await db.scalar(
                select(func.max(PeerMessageRow.delivered_at)).where(
                    PeerMessageRow.sender == leader,
                    PeerMessageRow.recipient == member,
                )
            )
            if read is None:
                return False
            heard = await db.scalar(
                select(func.max(PeerMessageRow.created_at)).where(
                    PeerMessageRow.recipient == leader,
                    PeerMessageRow.sender.in_((member, report_as)),
                )
            )
            joined = await db.scalar(
                select(SquadMemberRow.created_at).where(
                    SquadMemberRow.thread_key == member
                )
            )
        if joined is None:
            return False
        # SQLite drops the zone; the column holds UTC.
        joined_at = joined.replace(tzinfo=UTC).timestamp()
        return read > max(heard or 0.0, joined_at)

    async def replace(self, thread_key: str, messages: list[dict[str, Any]]) -> None:
        """Swap a thread's whole persisted transcript in one commit.

        Args:
            thread_key: The thread's key.
            messages: The wire messages that become the whole transcript.
        """
        async with self._factory() as db:
            await db.execute(
                delete(MessageRow).where(MessageRow.thread_key == thread_key)
            )
            for message in messages:
                db.add(MessageRow(thread_key=thread_key, message=message))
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
            await db.execute(
                delete(PeerMessageRow).where(
                    PeerMessageRow.recipient == thread_key,
                    PeerMessageRow.delivered_at.is_not(None),
                )
            )
            await db.commit()

    async def delete_session(self, thread_key: str) -> None:
        """Delete a thread's session row, transcript, mail and place in a squad.

        Args:
            thread_key: The thread's key.
        """
        async with self._factory() as db:
            await db.execute(
                delete(MessageRow).where(MessageRow.thread_key == thread_key)
            )
            await db.execute(
                delete(PeerMessageRow).where(PeerMessageRow.recipient == thread_key)
            )
            await db.execute(
                delete(SessionRow).where(SessionRow.thread_key == thread_key)
            )
            await leave(db, thread_key)
            await db.commit()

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
