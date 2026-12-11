"""Idle compaction: compact a thread once after it has sat idle.

A background loop, started and stopped with the daemon like the cron service.
Each pass looks at the threads whose idle stretch is still open (a turn has
ended on them and nothing has dealt with the silence since), and compacts the
ones whose idle limit has run out. A thread's own setting beats the global one;
neither is on unless an owner turned it on. The timer lives on the session row,
so a restart loses nothing and a thread already overdue compacts on the first
pass.
"""

import asyncio
import logging
from datetime import UTC, datetime, timedelta

from chief.agent.compaction import CompactResult
from chief.agent.manager import SessionManager
from chief.persistence.settings import IdleState
from chief.persistence.store import MessageStore

logger = logging.getLogger(__name__)

# How often the loop looks for idle threads, and so the finest an idle limit
# is honoured to (the commands refuse anything shorter).
CHECK_SECONDS = 60.0


class IdleCompactService:
    """Compacts each idle thread once, until its next turn."""

    def __init__(
        self,
        store: MessageStore,
        manager: SessionManager,
        global_s: int = 0,
        check_seconds: float = CHECK_SECONDS,
    ) -> None:
        """Set up the service; nothing runs until :meth:`start`.

        Args:
            store: Holds each thread's idle setting and timer.
            manager: Compacts a thread, refusing it mid-turn.
            global_s: Idle limit for threads with no setting of their own; 0 is
                off. Live: ``/idle-compact global`` sets it while running.
            check_seconds: How long the loop sleeps between passes.
        """
        self._store = store
        self._manager = manager
        self.global_s = global_s
        self._interval = check_seconds
        self._task: asyncio.Task[None] | None = None
        # Threads whose current idle stretch (named by the turn it follows) has
        # failed to compact once; a second failure gives the stretch up.
        self._failed: dict[str, datetime] = {}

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

    async def tick(self, now: datetime | None = None) -> None:
        """Compact every thread that is due, once each.

        Args:
            now: The time to judge idleness by; the clock when omitted.
        """
        now = now or datetime.now(UTC)
        for state in await self._store.idle_candidates():
            try:
                await self._visit(state, now)
            except Exception:
                # The thread stays open and is looked at again next pass; the
                # others must not wait on it.
                logger.exception("idle compaction check of %s failed", state.thread_key)

    async def _loop(self) -> None:
        while True:
            try:
                await self.tick()
            except asyncio.CancelledError:
                raise
            except Exception:
                # Same rule as the cron loop: one bad pass (a transient DB
                # error) must not end idle compaction until the next restart.
                logger.exception("idle compaction pass failed; retrying")
            await asyncio.sleep(self._interval)

    async def _visit(self, state: IdleState, now: datetime) -> None:
        limit = self.global_s if state.setting is None else state.setting
        ended = state.last_turn_at
        if limit <= 0 or ended is None or now - ended < timedelta(seconds=limit):
            return
        thread = state.thread_key
        result = await self._compact(thread)
        if result.status == "busy":
            return  # mid-turn: leave it, the next pass tries again
        if result.status == "failed" and self._failed.get(thread) != ended:
            self._failed[thread] = ended  # one retry at the next pass
            return
        self._failed.pop(thread, None)  # done, or given up: until its next turn
        await self._store.mark_idle_compacted(thread, ended)

    async def _compact(self, thread: str) -> CompactResult:
        try:
            result = await self._manager.compact(thread)
        except Exception as error:
            # Whatever went wrong is this thread's failure, not the loop's.
            logger.exception("idle compaction of %s crashed", thread)
            return CompactResult("failed", f"compaction failed: {error}")
        if result.status == "compacted":
            logger.info("idle compaction of %s: %s", thread, result.message)
        return result
