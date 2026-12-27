"""What waits to enter a thread's transcript: its mail and its squad's posts.

Mail is a ``peer_messages`` row per receiver; a post is one row for the whole
squad (``chief.persistence.board``). A reader sees both as mail.
"""

import time
from collections.abc import Sequence
from heapq import merge
from operator import attrgetter

from sqlalchemy import ColumnElement, delete, literal_column, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from chief.persistence.board import (
    forget_read_wakes,
    mark_posts_read,
    read_wakes,
    unread_posts,
    woken,
)
from chief.persistence.models import PeerMessageRow, SessionRow, SquadReaderRow
from chief.persistence.settings import SessionSettings

_ARRIVAL = attrgetter("created_at")


def _unread_by(thread_key: str) -> tuple[ColumnElement[bool], ColumnElement[bool]]:
    """Match the mail a thread has not read yet."""
    return (
        PeerMessageRow.recipient == thread_key,
        PeerMessageRow.delivered_at.is_(None),
    )


async def mark_read(db: AsyncSession, thread_key: str, ids: Sequence[str]) -> None:
    """Mark mail and posts as in a thread's transcript; the caller commits.

    Args:
        db: The open database session.
        thread_key: The reading thread.
        ids: The ids of what it read.
    """
    await db.execute(
        update(PeerMessageRow)
        .where(PeerMessageRow.id.in_(ids), *_unread_by(thread_key))
        .values(delivered_at=time.time())
    )
    await mark_posts_read(db, thread_key, ids)


async def forget_read(db: AsyncSession, thread_key: str) -> None:
    """Drop the mail and wakes a thread has read; the caller commits.

    Args:
        db: The open database session.
        thread_key: The thread whose transcript is wiped.
    """
    await db.execute(
        delete(PeerMessageRow).where(
            PeerMessageRow.recipient == thread_key,
            PeerMessageRow.delivered_at.is_not(None),
        )
    )
    await forget_read_wakes(db, thread_key)


class MailStore(SessionSettings):
    """Saves mail and lists what each thread has and has not read."""

    async def save_mail(self, mail: PeerMessageRow) -> None:
        """Save a message to a session, unread.

        Args:
            mail: The message row.
        """
        async with self._factory() as db:
            db.add(mail)
            await db.commit()

    async def unread_mail(self, thread_key: str) -> list[PeerMessageRow]:
        """List the messages and squad posts a thread has not read yet.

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
            posts = await unread_posts(db, thread_key)
            # Merged, not sorted: posts must stay in board order even if the
            # clock stepped back, as storing one marks all before it read.
            return list(merge(rows, posts, key=_ARRIVAL))

    async def owes_wake(self, thread_key: str) -> bool:
        """Tell whether something unread is meant to start a turn on a thread.

        A post that does not mention it waits for its next turn instead.

        Args:
            thread_key: The receiving thread's key.
        """
        async with self._factory() as db:
            mail = select(PeerMessageRow.id).where(*_unread_by(thread_key))
            if await db.scalar(mail.limit(1)) is not None:
                return True
            mine = woken().where(SquadReaderRow.thread_key == thread_key)
            return await db.scalar(mine.limit(1)) is not None

    async def read_mail(
        self, thread_key: str, label: str, limit: int
    ) -> list[PeerMessageRow]:
        """List the last messages with one sender label that a thread has read.

        A squad post counts if it woke the thread. Compaction does not touch
        them; ``clear`` drops them.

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
            posts = await read_wakes(db, thread_key, label, limit)
            return list(merge(list(rows)[::-1], posts, key=_ARRIVAL))[-limit:]

    async def unread_threads(self) -> list[tuple[str, str]]:
        """List the existing threads with something unread that is to wake them.

        Returns:
            One ``(thread_key, channel)`` pair per thread.
        """
        async with self._factory() as db:
            unread = select(PeerMessageRow.recipient).where(
                PeerMessageRow.delivered_at.is_(None)
            )
            rows = await db.execute(
                select(SessionRow.thread_key, SessionRow.channel).where(
                    or_(
                        SessionRow.thread_key.in_(unread),
                        SessionRow.thread_key.in_(woken()),
                    )
                )
            )
            return [(thread_key, channel) for thread_key, channel in rows]
