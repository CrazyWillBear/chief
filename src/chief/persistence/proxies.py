"""Proxy settings: which session speaks to the owner for another."""

from collections.abc import Callable

from sqlalchemy import select, update

from chief.persistence.db import SessionFactory
from chief.persistence.models import SessionRow


class ProxyStore:
    """Reads and writes proxies, one commit per operation."""

    def __init__(
        self,
        session_factory: SessionFactory,
        changed: Callable[[], None] = lambda: None,
    ) -> None:
        """Bind the store to a session factory.

        Args:
            session_factory: Opens one database session per operation.
            changed: Called after each write has committed.
        """
        self._factory = session_factory
        self._changed = changed

    async def proxies(self) -> dict[str, str]:
        """Map each session that reaches the owner through another to that one."""
        async with self._factory() as db:
            rows = await db.execute(
                select(SessionRow.thread_key, SessionRow.proxy).where(
                    SessionRow.proxy.is_not(None)
                )
            )
            return {thread_key: proxy for thread_key, proxy in rows if proxy}

    async def set_proxy(self, thread_key: str, proxy: str | None) -> None:
        """Set the session that speaks to the owner for another.

        Args:
            thread_key: The session; one with no row is ignored.
            proxy: The session to speak for it, or None for none.
        """
        async with self._factory() as db:
            await db.execute(
                update(SessionRow)
                .where(SessionRow.thread_key == thread_key)
                .values(proxy=proxy)
            )
            await db.commit()
        self._changed()
