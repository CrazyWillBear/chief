"""The per-thread turn lock, announcing each taking and leaving.

A status page shows a chat as working while its lock is held. Turns, compaction
and clear/delete all take the lock through ``async with`` or ``acquire``, so
announcing from the lock itself covers every holder.
"""

import asyncio
from collections.abc import Callable
from typing import Literal


class TurnLock(asyncio.Lock):
    """An asyncio lock that calls ``on_change`` after each acquire and release."""

    def __init__(self, on_change: Callable[[], None]) -> None:
        """Build an unlocked lock.

        Args:
            on_change: Called after the lock is taken and after it is let go.
        """
        super().__init__()
        self._on_change = on_change

    async def acquire(self) -> Literal[True]:
        """Wait for the lock, then announce it is taken."""
        taken = await super().acquire()
        self._on_change()
        return taken

    def release(self) -> None:
        """Let the lock go, then announce it is free."""
        super().release()
        self._on_change()
