"""The lock squad changes hold, which says when one may have been made."""

import asyncio
from collections.abc import Awaitable, Callable
from types import TracebackType


class ChangeLock:
    """Runs squad changes one at a time and announces each once it is over."""

    def __init__(self, on_change: Callable[[set[str]], Awaitable[None]]) -> None:
        """Create the lock, unheld.

        Args:
            on_change: Called after each holder that finished without an error,
                with the lock free again and the keys that holder named.
        """
        self._lock = asyncio.Lock()
        self._on_change = on_change
        self._touched: set[str] = set()

    async def __aenter__(self) -> set[str]:
        """Wait for the change before this one.

        Returns:
            An empty set, for the ``Squad.key`` of each squad the holder changes.
        """
        await self._lock.acquire()
        self._touched = set()
        return self._touched

    async def __aexit__(
        self,
        kind: type[BaseException] | None,
        error: BaseException | None,
        trace: TracebackType | None,
    ) -> None:
        """Free the lock, then announce the change unless it was refused."""
        touched = self._touched  # the next holder replaces it
        self._lock.release()
        if error is None:
            await self._on_change(touched)
