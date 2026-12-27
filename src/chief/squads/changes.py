"""The lock squad changes hold, which says when one may have been made."""

import asyncio
from collections.abc import Awaitable, Callable
from types import TracebackType


class ChangeLock:
    """Runs squad changes one at a time and announces each once it is over."""

    def __init__(self, on_change: Callable[[], Awaitable[None]]) -> None:
        """Create the lock, unheld.

        Args:
            on_change: Called after each holder that finished without an error,
                with the lock free again.
        """
        self._lock = asyncio.Lock()
        self._on_change = on_change

    async def __aenter__(self) -> None:
        """Wait for the change before this one."""
        await self._lock.acquire()

    async def __aexit__(
        self,
        kind: type[BaseException] | None,
        error: BaseException | None,
        trace: TracebackType | None,
    ) -> None:
        """Free the lock, then announce the change unless it was refused."""
        self._lock.release()
        if error is None:
            await self._on_change()
