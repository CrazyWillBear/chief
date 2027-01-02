"""Per-thread settings: the columns of a thread's session row."""

from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import or_, select, update
from sqlalchemy.orm import InstrumentedAttribute

from chief.owner import WEB_MAIN
from chief.persistence.board import newest_post
from chief.persistence.db import SessionFactory
from chief.persistence.models import SessionRow, SquadRow


@dataclass(frozen=True)
class IdleState:
    """What decides whether a thread is due an idle compaction."""

    thread_key: str
    setting: int | None  # seconds idle first; None follows the global, 0 is off
    last_turn_at: datetime | None  # when its last turn ended, in UTC
    compacted: bool  # this idle stretch has been dealt with; a turn clears it


def _idle_state(row: SessionRow) -> IdleState:
    ended = row.last_turn_at
    if ended is not None and ended.tzinfo is None:
        ended = ended.replace(tzinfo=UTC)  # sqlite stores no zone; all of it is UTC
    return IdleState(
        row.thread_key, row.idle_compact_s, ended, bool(row.idle_compacted)
    )


class SessionSettings:
    """Reads and writes one thread's settings, one commit per operation."""

    def __init__(
        self,
        session_factory: SessionFactory,
        owner_thread: Callable[[str, str], bool] = lambda channel, thread: False,
    ) -> None:
        """Bind the store to a session factory.

        Args:
            session_factory: Opens one database session per operation.
            owner_thread: Tells from a channel and thread key whether it is the
                owner's own thread, which starts out guarded.
        """
        self._factory = session_factory
        self._owner_thread = owner_thread

    async def channel(self, thread_key: str) -> str | None:
        """Look up a thread's origin channel, the first device that spoke on it.

        Args:
            thread_key: The thread's key.

        Returns:
            The channel, or None if the thread has no session row.
        """
        return await self._row_value(thread_key, SessionRow.channel)

    async def stream_policy(self, thread_key: str) -> dict[str, Any] | None:
        """Look up a thread's persisted stream-policy override.

        Args:
            thread_key: The thread's key.

        Returns:
            The override, or None if there is none.

        Raises:
            ValueError: If what is stored is not JSON.
        """
        return await self._row_value(thread_key, SessionRow.stream_policy)

    async def set_stream_policy(
        self, thread_key: str, policy: dict[str, Any] | None
    ) -> None:
        """Persist or clear a thread's stream-policy override.

        Args:
            thread_key: The thread's key; a thread with no row is ignored.
            policy: The override, or None to clear it.
        """
        await self._set_row_value(thread_key, SessionRow.stream_policy, policy)

    async def shielded(self, thread_key: str) -> bool:
        """Tell whether a thread is guarded: not deleted, and cleared only by the owner.

        Args:
            thread_key: The thread's key.
        """
        return bool(await self._row_value(thread_key, SessionRow.shielded))

    async def set_shielded(self, thread_key: str, shielded: bool) -> None:
        """Guard or unguard a thread.

        Args:
            thread_key: The thread's key; a thread with no row is ignored.
            shielded: Whether it is guarded from now on.
        """
        await self._set_row_value(thread_key, SessionRow.shielded, shielded)

    async def set_made_by(self, thread_key: str, creator: str) -> None:
        """Record the agent thread that created a session.

        Args:
            thread_key: The new session's key; a thread with no row is ignored.
            creator: The creating agent's thread key.
        """
        await self._set_row_value(thread_key, SessionRow.made_by, creator)

    async def mark_owner_typed(self, thread_key: str) -> None:
        """Record that the owner typed in a session, a command included.

        Args:
            thread_key: The session's key; a thread with no row is ignored.
        """
        await self._set_row_value(thread_key, SessionRow.owner_typed, True)

    async def made_by(self, thread_key: str) -> str | None:
        """Return the agent thread that created a session, or None.

        Args:
            thread_key: The session's key.
        """
        return await self._row_value(thread_key, SessionRow.made_by)

    async def made_unasked(self, thread_key: str, creator: str) -> bool:
        """Tell whether this agent made a session and the owner never typed in it.

        Args:
            thread_key: The session's key.
            creator: The agent's thread key.
        """
        async with self._factory() as db:
            row = await db.get(SessionRow, thread_key)
            return row is not None and row.made_by == creator and not row.owner_typed

    async def verified(self, thread_key: str) -> bool:
        """Tell whether the owner has verified a thread.

        Args:
            thread_key: The thread's key.
        """
        return bool(await self._row_value(thread_key, SessionRow.verified))

    async def set_verified(self, thread_key: str, verified: bool) -> None:
        """Verify or unverify a thread; the caller has checked it may be.

        Args:
            thread_key: The thread's key; a thread with no row is ignored.
            verified: Whether it is verified from now on.
        """
        await self._set_row_value(thread_key, SessionRow.verified, verified)

    async def start_owner_threads(self) -> None:
        """Give the owner's own threads their flags at boot.

        Main is always guarded and verified. On any other owner thread only a flag
        still NULL is set: one the owner unguarded before verified existed stays
        unguarded and unverified, and the rest are guarded and verified.
        """
        async with self._factory() as db:
            await db.execute(
                update(SessionRow)
                .where(SessionRow.thread_key == WEB_MAIN)
                .values(shielded=True, verified=True)
            )
            rows = await db.scalars(
                select(SessionRow).where(SessionRow.verified.is_(None))
            )
            for row in rows:
                if not self._owner_thread(row.channel, row.thread_key):
                    continue
                if row.shielded is False:
                    row.verified = False
                else:
                    row.shielded = True
                    row.verified = True
            await db.commit()

    async def start_read_marks(self) -> None:
        """Mark every chat and group chat that has no read mark as read up to now.

        Run at boot, so chats from before the mark existed stay read while anything
        written after this point is unread.
        """
        async with self._factory() as db:
            await db.execute(
                update(SessionRow)
                .where(SessionRow.read_to.is_(None))
                .values(read_to=datetime.now(UTC))
            )
            await db.execute(
                update(SquadRow)
                .where(SquadRow.owner_read.is_(None))
                .values(owner_read=newest_post(SquadRow.id))
                .execution_options(synchronize_session=False)
            )
            await db.commit()

    async def set_read_to(self, thread_key: str, at: float) -> bool:
        """Move a chat's read mark forward to an epoch time; never back.

        Args:
            thread_key: The thread's key.
            at: Epoch seconds the owner has read up to.

        Returns:
            True when the mark moved; False when the chat has no row or the mark is
            already at or past ``at``.
        """
        moment = datetime.fromtimestamp(at, UTC)
        async with self._factory() as db:
            # One conditional write: a read of the mark then a write of it would let
            # an older move overwrite a newer one that landed in between.
            moved = await db.scalar(
                update(SessionRow)
                .where(
                    SessionRow.thread_key == thread_key,
                    or_(SessionRow.read_to.is_(None), SessionRow.read_to < moment),
                )
                .values(read_to=moment)
                .returning(SessionRow.thread_key)
            )
            await db.commit()
            return moved is not None

    async def _row_value[T](
        self, thread_key: str, column: InstrumentedAttribute[T]
    ) -> T | None:
        """One column of a thread's session row; None when it has no row."""
        async with self._factory() as db:
            value: T | None = await db.scalar(
                select(column).where(SessionRow.thread_key == thread_key)
            )
            return value

    async def _set_row_value[T](
        self, thread_key: str, column: InstrumentedAttribute[T], value: T
    ) -> None:
        """Set one column of a thread's session row; a thread with no row is ignored."""
        await self._set_row(thread_key, {column.key: value})

    async def _set_row(self, thread_key: str, values: dict[str, Any]) -> None:
        """Set columns of a thread's session row; a thread with no row is ignored."""
        # One statement: a delete between a read and a write would fail the write.
        async with self._factory() as db:
            await db.execute(
                update(SessionRow)
                .where(SessionRow.thread_key == thread_key)
                .values(values)
            )
            await db.commit()

    async def idle_state(self, thread_key: str) -> IdleState | None:
        """Read a thread's idle-compaction setting and timer.

        Args:
            thread_key: The thread's key.

        Returns:
            Its state, or None if the thread has no session row.
        """
        async with self._factory() as db:
            row = await db.get(SessionRow, thread_key)
            return _idle_state(row) if row else None

    async def set_idle_compact_s(self, thread_key: str, seconds: int | None) -> None:
        """Persist a thread's own idle-compact setting.

        Args:
            thread_key: The thread's key; a thread with no row is ignored.
            seconds: Idle time before it compacts, 0 for off, or None to follow
                the global setting.
        """
        await self._set_row_value(thread_key, SessionRow.idle_compact_s, seconds)

    async def set_error(self, thread_key: str, text: str | None) -> None:
        """Keep the error that ended a thread's turn, or clear it with None.

        Args:
            thread_key: The thread's key; a thread with no row is ignored.
            text: The owner-visible error text, or None once a turn has run.
        """
        await self._set_row_value(thread_key, SessionRow.error, text)

    async def error_of(self, thread_key: str) -> str | None:
        """Read the error a thread's last turn ended with, if any.

        Args:
            thread_key: The thread's key.

        Returns:
            The error text, or None for no error or no session row.
        """
        return await self._row_value(thread_key, SessionRow.error)

    async def mark_turn_ended(self, thread_key: str, at: datetime) -> None:
        """Start a thread's idle timer over: a turn just ended.

        Args:
            thread_key: The thread's key; a thread with no row is ignored.
            at: When the turn ended.
        """
        await self._set_row(thread_key, {"last_turn_at": at, "idle_compacted": False})

    async def mark_idle_compacted(
        self, thread_key: str, last_turn_at: datetime
    ) -> None:
        """Record that an idle stretch has been dealt with.

        Args:
            thread_key: The thread's key.
            last_turn_at: The turn end that stretch began at; a turn that has
                ended since started a new stretch, which this leaves running.
        """
        # One statement, so a turn ending between a read and a write can't be
        # overwritten.
        async with self._factory() as db:
            await db.execute(
                update(SessionRow)
                .where(SessionRow.thread_key == thread_key)
                .where(SessionRow.last_turn_at == last_turn_at)
                .values(idle_compacted=True)
            )
            await db.commit()

    async def idle_candidates(self) -> list[IdleState]:
        """List the threads whose idle timer is running.

        Returns:
            Those where a turn has ended and its idle stretch is still open.
        """
        async with self._factory() as db:
            rows = await db.scalars(
                select(SessionRow).where(
                    SessionRow.last_turn_at.is_not(None),
                    SessionRow.idle_compacted.is_not(True),
                )
            )
            return [_idle_state(row) for row in rows]

    async def idle_pins(self) -> dict[str, int]:
        """List the threads with their own idle-compact setting.

        Returns:
            Thread key to its setting in seconds (0 is off).
        """
        async with self._factory() as db:
            rows = await db.execute(
                select(SessionRow.thread_key, SessionRow.idle_compact_s).where(
                    SessionRow.idle_compact_s.is_not(None)
                )
            )
            return {thread_key: seconds for thread_key, seconds in rows}

    async def clear_idle_pins(self) -> None:
        """Make every thread follow the global idle-compact setting again."""
        async with self._factory() as db:
            await db.execute(
                update(SessionRow)
                .where(SessionRow.idle_compact_s.is_not(None))
                .values(idle_compact_s=None)
            )
            await db.commit()
