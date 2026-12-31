"""Deletes each finished temporary session a week after it finished, unless guarded."""

import logging
import time
from collections.abc import Awaitable, Callable

from chief.agent.manager import SessionManager
from chief.agent.wipe import ShieldedError
from chief.periodic import Periodic
from chief.persistence.finished import Finished, FinishedStore
from chief.persistence.models import ScheduleRow
from chief.schedule_text import ended_note
from chief.squads.finishing import Tidy
from chief.squads.text import short_name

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
        tell_owner: Callable[[str], Awaitable[None]],
        check_seconds: float = _CHECK_SECONDS,
    ) -> None:
        """Set up the service; nothing runs until :meth:`start`.

        Args:
            finished: Lists the finished sessions.
            manager: Deletes a session, refusing one that is mid-turn.
            tidy: Ends what a finished session left running.
            tell_owner: Tells the owner which schedules a delete ended.
            check_seconds: How long the loop sleeps between passes.
        """
        super().__init__(check_seconds)
        self._finished = finished
        self._manager = manager
        self._tidy = tidy
        self._tell_owner = tell_owner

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
        ended: list[ScheduleRow] = []
        try:
            deleted = await self._manager.delete(done.thread_key, ended=ended)
        except ShieldedError:
            return  # it goes at a later pass, once the owner unguards it
        if deleted:
            logger.info("deleted %s, which finished a week ago", done.thread_key)
        if ended:  # the owner approved each command, and nobody asked before it went
            name = short_name(done.thread_key)
            await self._tell_owner(
                f"The finished session {name} is over a week old, so it was deleted.\n"
                + ended_note(name, ended)
            )
