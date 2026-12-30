"""Deletes each finished temporary session a week after it finished, unless guarded."""

import logging
import time

from chief.agent.manager import SessionManager
from chief.agent.wipe import ShieldedError
from chief.periodic import Periodic
from chief.persistence.finished import Finished, FinishedStore
from chief.squads.finishing import Tidy

logger = logging.getLogger(__name__)

KEEP_SECONDS = 7 * 24 * 3600.0
_CHECK_SECONDS = 3600.0


class FinishedCleanup(Periodic):
    """Tidies up after finished sessions, and deletes the old ones."""

    def __init__(
        self,
        finished: FinishedStore,
        manager: SessionManager,
        tidy: Tidy,
        check_seconds: float = _CHECK_SECONDS,
    ) -> None:
        """Set up the service; nothing runs until :meth:`start`.

        Args:
            finished: Lists the finished sessions.
            manager: Deletes a session, refusing one that is mid-turn.
            tidy: Ends what a finished session left running.
            check_seconds: How long the loop sleeps between passes.
        """
        super().__init__(check_seconds)
        self._finished = finished
        self._manager = manager
        self._tidy = tidy

    async def tick(self, now: float | None = None) -> None:
        """Visit every finished session once.

        Args:
            now: The time in epoch seconds; the clock when omitted.
        """
        now = time.time() if now is None else now
        for done in await self._finished.all():
            try:
                await self._visit(done, now)
            except Exception:
                # Looked at again next pass; the others must not wait on it.
                logger.exception("cleanup of finished %s failed", done.thread_key)

    async def _visit(self, done: Finished, now: float) -> None:
        # Again, as a death right after the finish was saved skipped it.
        await self._tidy(done.thread_key)
        if now - done.at < KEEP_SECONDS:
            return
        try:
            deleted = await self._manager.delete(done.thread_key, actor="schedule")
        except ShieldedError:
            return  # it goes at a later pass, once the owner unguards it
        if deleted:
            logger.info("deleted %s, which finished a week ago", done.thread_key)
