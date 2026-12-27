"""What a schedule does when it fires: wake a session or run a command."""

import asyncio
import logging
from collections import defaultdict
from collections.abc import Awaitable, Callable
from typing import Any

from chief.adapters.base import SYSTEM, HandleMessage, Message
from chief.persistence.db import SessionFactory
from chief.persistence.models import ScheduleRow

logger = logging.getLogger(__name__)

#: Runs one command on a named shell thread, returning the shell result dict
#: (``ShellService.run``). A command schedule cannot fire without one.
RunCommand = Callable[[str, str], Awaitable[dict[str, Any]]]

#: Wipes a thread's transcript (``SessionManager.clear``); False if mid-turn.
ClearSession = Callable[[str], Awaitable[bool]]


class Firing:
    """Runs due schedules."""

    def __init__(
        self,
        factory: SessionFactory,
        wake: HandleMessage,
        run_command: RunCommand | None,
        clear_session: ClearSession | None,
    ) -> None:
        """Set up what a fired schedule acts through.

        Args:
            factory: Database session factory.
            wake: Runs the woken session's turn.
            run_command: Runs a command schedule; without it none can fire.
            clear_session: Wipes a fresh schedule's target transcript.
        """
        self._factory = factory
        self._wake = wake
        self._run_command = run_command
        self._clear_session = clear_session
        # Schedules that wake the same thread fire one at a time: a fresh one's
        # wipe is refused while another's turn is running there.
        self._threads: defaultdict[str, asyncio.Lock] = defaultdict(asyncio.Lock)

    async def run(self, schedule: ScheduleRow) -> None:
        """Fire a schedule once; a failure is logged and never retried.

        Args:
            schedule: The schedule to fire.
        """
        # The turn may have run and spent before it failed (say, on sending its
        # reply), so a retry could do the same work twice.
        try:
            await self._fire(schedule)
        except Exception:
            logger.exception(
                "schedule %s run failed: %s", schedule.id, schedule.description
            )

    async def _fire(self, schedule: ScheduleRow) -> None:
        logger.info("schedule %s fired: %s", schedule.id, schedule.description)
        if schedule.command:
            await self._run_scheduled_command(schedule.id, schedule.command)
            return
        # The wait for a thread can outlast the row as it was when it came due:
        # the owner may since have deleted it, or moved it to another thread.
        current: ScheduleRow | None = schedule
        while current is not None:
            thread = current.wake_thread
            async with self._threads[thread]:
                current = await self._reread(schedule)
                if current is not None and current.wake_thread == thread:
                    await self._wake_thread(current)
                    return
        logger.info("schedule %s was deleted before its turn", schedule.id)

    async def _reread(self, schedule: ScheduleRow) -> ScheduleRow | None:
        """Load the schedule as it is now; None once it is deleted."""
        async with self._factory() as db:
            row = await db.get(ScheduleRow, schedule.id)
        # sqlite hands a deleted schedule's id out again.
        if row is None or row.created_at != schedule.created_at:
            return None
        return row

    async def _wake_thread(self, schedule: ScheduleRow) -> None:
        """Run a prompt schedule's turn in the thread it wakes."""
        if schedule.fresh:
            await self._refresh(schedule)
        await self._wake(
            Message(
                channel=schedule.wake_channel,
                sender=SYSTEM,
                thread_key=schedule.wake_thread,
                text=f"[schedule #{schedule.id}: {schedule.description}]\n"
                f"{schedule.prompt}",
            )
        )

    async def _refresh(self, schedule: ScheduleRow) -> None:
        """Wipe a fresh schedule's target transcript before it fires."""
        # A failed or refused wipe (no clearer wired, thread mid-turn) still
        # fires — a brief on stale context beats a skipped brief — but is logged.
        if self._clear_session is None:
            logger.warning(
                "schedule %s is fresh but no session clearer is wired", schedule.id
            )
            return
        try:
            cleared = await self._clear_session(schedule.wake_thread)
        except Exception:
            logger.exception(
                "schedule %s: clearing %s failed, firing without a refresh",
                schedule.id,
                schedule.wake_thread,
            )
            return
        if not cleared:
            logger.warning(
                "schedule %s: %s is busy or stopped, firing without a refresh",
                schedule.id,
                schedule.wake_thread,
            )

    async def _run_scheduled_command(self, schedule_id: int, command: str) -> None:
        """Run a command row on its own shell thread, ``cron:<id>``."""
        # The dedicated thread keeps scheduled work from mutating a
        # conversation's persistent shell (cwd, environment).
        if self._run_command is None:
            logger.error(
                "schedule %s has a command but no shell runner is wired", schedule_id
            )
            return
        result = await self._run_command(f"cron:{schedule_id}", command)
        logger.info("schedule %s command exit=%s", schedule_id, result.get("exit_code"))
