"""Hand chief over to the job in its desktop, once that runs."""

import asyncio
import logging
from pathlib import Path

from chief.handover import desktop_wants_chief
from chief.periodic import Periodic
from chief.restart.controller import RestartController

logger = logging.getLogger(__name__)

POLL_SECONDS = 2.0


class GiveWay(Periodic):
    """Restarts chief when its desktop opens.

    A plain restart is all it takes: turns end or are resumed as in any other, the
    lock falls free, and the restarted process sees the desktop's job and waits.
    """

    def __init__(self, restart: RestartController, instance: Path) -> None:
        """Set up the check; nothing runs until ``start``.

        Args:
            restart: Restarts once running turns have ended.
            instance: The instance directory.
        """
        super().__init__(POLL_SECONDS)
        self._restart = restart
        self._instance = instance

    async def tick(self) -> None:
        """Restart if chief's desktop is ready for it."""
        if await asyncio.to_thread(desktop_wants_chief, self._instance):
            logger.info("chief's desktop is open: handing over to the chief there")
            self._restart.request()
            await self._restart.fire_if_requested()
