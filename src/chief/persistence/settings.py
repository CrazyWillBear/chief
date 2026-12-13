"""Per-thread settings: the columns of a thread's session row."""

from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import select, update
from sqlalchemy.orm import InstrumentedAttribute

from chief.persistence.db import SessionFactory
from chief.persistence.models import SessionRow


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

    def __init__(self, session_factory: SessionFactory) -> None:
        """Bind the store to a session factory.

        Args:
            session_factory: Opens one database session per operation.
        """
        self._factory = session_factory

    async def channel(self, thread_key: str) -> str | None:
        """Look up a thread's origin channel, the first device that spoke on it.

        Args:
            thread_key: The thread's key.

        Returns:
            The channel, or None if the thread has no session row.
        """
        return await self._row_value(thread_key, SessionRow.channel)

    async def model_override(self, thread_key: str) -> str | None:
        """Look up the owner's per-thread model override.

        Args:
            thread_key: The thread's key.

        Returns:
            The override, or None if there is none.
        """
        return await self._row_value(thread_key, SessionRow.model_override)

    async def set_model_override(self, thread_key: str, model: str) -> None:
        """Persist the owner's per-thread model override.

        Args:
            thread_key: The thread's key; a thread with no row is ignored.
            model: The model to use for the thread.
        """
        await self._set_row_value(thread_key, SessionRow.model_override, model)

    async def effort_override(self, thread_key: str) -> str | None:
        """Look up the owner's per-thread reasoning effort (``/effort``).

        Args:
            thread_key: The thread's key.

        Returns:
            The level, or None when the thread uses its model's default.
        """
        return await self._row_value(thread_key, SessionRow.effort_override)

    async def set_effort_override(self, thread_key: str, effort: str | None) -> None:
        """Persist or clear the owner's per-thread reasoning effort.

        Args:
            thread_key: The thread's key; a thread with no row is ignored.
            effort: The level, or None for the model's default.
        """
        await self._set_row_value(thread_key, SessionRow.effort_override, effort)

    async def stream_policy(self, thread_key: str) -> dict[str, Any] | None:
        """Look up a thread's persisted stream-policy override.

        Args:
            thread_key: The thread's key.

        Returns:
            The override, or None if there is none.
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

    async def mcp_tools(self, thread_key: str) -> list[str] | None:
        """A thread's opt-in MCP tool globs, or None when it has none."""
        return await self._row_value(thread_key, SessionRow.mcp_tools)

    async def set_mcp_tools(self, thread_key: str, globs: list[str] | None) -> None:
        """Persist or clear a thread's opt-in MCP tool globs (no row: ignored)."""
        await self._set_row_value(thread_key, SessionRow.mcp_tools, globs)

    async def mcp_hidden(self, thread_key: str) -> list[str] | None:
        """A thread's hidden MCP tool globs, or None when it has none."""
        return await self._row_value(thread_key, SessionRow.mcp_hidden)

    async def set_mcp_hidden(self, thread_key: str, globs: list[str] | None) -> None:
        """Persist or clear a thread's hidden MCP tool globs (no row: ignored)."""
        await self._set_row_value(thread_key, SessionRow.mcp_hidden, globs)

    async def _row_value[T](
        self, thread_key: str, column: InstrumentedAttribute[T]
    ) -> T | None:
        """One column of a thread's session row; None when it has no row."""
        async with self._factory() as db:
            row = await db.get(SessionRow, thread_key)
            value: T | None = getattr(row, column.key) if row else None
            return value

    async def _set_row_value[T](
        self, thread_key: str, column: InstrumentedAttribute[T], value: T
    ) -> None:
        """Set one column of a thread's session row; a thread with no row is ignored."""
        async with self._factory() as db:
            row = await db.get(SessionRow, thread_key)
            if row is not None:
                setattr(row, column.key, value)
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

    async def mark_turn_ended(self, thread_key: str, at: datetime) -> None:
        """Start a thread's idle timer over: a turn just ended.

        Args:
            thread_key: The thread's key; a thread with no row is ignored.
            at: When the turn ended.
        """
        async with self._factory() as db:
            row = await db.get(SessionRow, thread_key)
            if row is not None:
                row.last_turn_at = at
                row.idle_compacted = False
                await db.commit()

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
