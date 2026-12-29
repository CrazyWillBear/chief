"""A background loop that runs one pass, sleeps, and runs the next."""

import asyncio
import logging
from abc import ABC, abstractmethod

logger = logging.getLogger(__name__)


class Periodic(ABC):
    """Runs :meth:`tick` once at the start and then again after each pause."""

    def __init__(self, every_seconds: float) -> None:
        """Set up the loop; nothing runs until :meth:`start`.

        Args:
            every_seconds: How long it sleeps between passes.
        """
        self._interval = every_seconds
        self._task: asyncio.Task[None] | None = None

    @abstractmethod
    async def tick(self) -> None:
        """Do one pass."""

    def start(self) -> None:
        """Start the loop."""
        self._task = asyncio.create_task(self._loop())

    async def stop(self) -> None:
        """Cancel the loop and wait for it to end."""
        if self._task is not None:
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass

    async def _loop(self) -> None:
        while True:
            try:
                await self.tick()
            except Exception:
                # Same rule as the cron loop: one bad pass (a transient DB
                # error) must not end the loop until the next restart.
                logger.exception("%s pass failed; retrying", type(self).__name__)
            await asyncio.sleep(self._interval)
