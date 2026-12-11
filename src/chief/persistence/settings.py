"""Per-thread settings: the columns of a thread's session row."""

from typing import Any

from sqlalchemy.orm import InstrumentedAttribute

from chief.persistence.db import SessionFactory
from chief.persistence.models import SessionRow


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
