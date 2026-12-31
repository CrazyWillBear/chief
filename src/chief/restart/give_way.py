"""Hand chief over to the job in its desktop, once that runs."""

import asyncio
import logging
import time
from collections.abc import Callable
from functools import partial
from pathlib import Path

from chief.handover import desktop_wants_chief
from chief.periodic import Periodic
from chief.restart.controller import DRAIN_TIMEOUT_SECONDS, RestartController
from chief.restart.inflight import InflightLog

logger = logging.getLogger(__name__)

POLL_SECONDS = 2.0
#: How long a move waits for work outside a turn: commands can run back to back.
OUTSIDE_SECONDS = 600.0


class GiveWay(Periodic):
    """Restarts chief when its desktop opens.

    A plain restart is all it takes: turns end or are resumed as in any other, the
    lock falls free, and the restarted process sees the desktop's job and waits. It
    can always wait a little, so it comes after what a restart would cut for good: an
    update, an approved call or a scheduled command.
    """

    def __init__(
        self,
        restart: RestartController,
        inflight: InflightLog,
        instance: Path,
        updating: Callable[[], bool],
    ) -> None:
        """Set up the check; nothing runs until ``start``.

        Args:
            restart: Holds new turns, and restarts.
            inflight: Knows which messages still wait for their answer.
            instance: The instance directory.
            updating: Says whether an update is moving the code.
        """
        super().__init__(POLL_SECONDS)
        self._restart = restart
        self._inflight = inflight
        self._instance = instance
        self._updating = updating
        self._due_since: float | None = None

    async def tick(self) -> None:
        """Restart if chief's desktop is ready for it."""
        if not await asyncio.to_thread(desktop_wants_chief, self._instance):
            self._due_since = None
            self._restart.withdraw()  # a wait only the desktop asked for ends
            return
        if await asyncio.to_thread(self._updating):
            self._due_since = None  # an update holds the move; the desktop still waits
            return
        now = time.monotonic()
        self._due_since = self._due_since or now
        if self._restart.waiting():
            return  # the wait for subagents makes the restart due itself
        # A handover into a config chief cannot start from would leave it down.
        if not await self._restart.startable():
            return
        late = now - self._due_since > OUTSIDE_SECONDS
        if self._restart.works_outside() and not late:
            return
        logger.info("chief's desktop is open: handing over to the chief there")
        desktop = partial(desktop_wants_chief, self._instance)
        if self._restart.request(can_wait=not late, wanted=desktop):
            return  # waits for running subagents first
        await self._restart.fire_once_answered(
            self._inflight.answering, within=DRAIN_TIMEOUT_SECONDS
        )
