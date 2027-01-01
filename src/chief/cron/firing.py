"""What a schedule does when it fires: wake a session or run a command."""

import asyncio
import logging
import time
from collections import defaultdict
from collections.abc import Awaitable, Callable
from datetime import datetime
from typing import Any

from chief.adapters.base import SYSTEM, HandleMessage, Message
from chief.agent.wipe import ShieldedError
from chief.persistence.db import SessionFactory
from chief.persistence.models import ScheduleRow
from chief.persistence.store import MessageStore

logger = logging.getLogger(__name__)

#: Runs a schedule's command, returning the shell's result: the chat it belongs to
#: (None once that is deleted), its id, the command.
RunCommand = Callable[[str | None, int, str], Awaitable[dict[str, Any]]]

#: Wipes a thread's transcript (``SessionManager.refresh``); False if mid-turn.
ClearSession = Callable[[str], Awaitable[bool]]

#: Records one notice on the owner's primary thread; True once it is recorded.
NotifyOwner = Callable[[str], Awaitable[bool]]


def _told_key(schedule: ScheduleRow) -> tuple[int, datetime, str]:
    return schedule.id, schedule.created_at, schedule.wake_thread


class Firing:
    """Runs due schedules."""

    def __init__(
        self,
        factory: SessionFactory,
        wake: HandleMessage,
        run_command: RunCommand | None,
        clear_session: ClearSession | None,
        notify: NotifyOwner | None,
    ) -> None:
        """Set up what a fired schedule acts through.

        Args:
            factory: Database session factory.
            wake: Runs the woken session's turn.
            run_command: Runs a command schedule; without it none can fire.
            clear_session: Wipes a fresh schedule's target transcript.
            notify: Tells the owner of a wipe that a guard prevented.
        """
        self._factory = factory
        self._wake = wake
        self._run_command = run_command
        self._clear_session = clear_session
        self._notify = notify
        # The (schedule, thread) pairs the owner has been told are guarded, so a
        # frequent schedule does not say so at every fire. A schedule is known by
        # its creation time too, as sqlite hands a deleted one's id out again.
        self._told: set[tuple[int, datetime, str]] = set()
        # Schedules that wake the same thread fire one at a time: a fresh one's
        # wipe is refused while another's turn is running there.
        self._threads: defaultdict[str, asyncio.Lock] = defaultdict(asyncio.Lock)

    async def run(self, schedule: ScheduleRow, live: Callable[[], bool]) -> None:
        """Fire a schedule once; a failure is logged and never retried.

        Args:
            schedule: The schedule to fire.
            live: Whether the schedule is still there, asked right before its
                command runs.
        """
        # The turn may have run and spent before it failed (say, on sending its
        # reply), so a retry could do the same work twice.
        try:
            await self._fire(schedule, live)
        except Exception:
            logger.exception(
                "schedule %s run failed: %s", schedule.id, schedule.description
            )

    async def _fire(self, schedule: ScheduleRow, live: Callable[[], bool]) -> None:
        logger.info("schedule %s fired: %s", schedule.id, schedule.description)
        if schedule.command:
            # Deleted after it came due, its chat's delete ended it: it must not run.
            row = await self._reread(schedule)
            chat = await self._chat_of(schedule)
            if row is None or not live():  # not live: deleted during those reads
                logger.info("schedule %s was deleted before its run", schedule.id)
                return
            await self._run_scheduled_command(chat, schedule.id, schedule.command)
            return
        # The wait for a thread can outlast the row as it was when it came due:
        # the owner may since have deleted it, or moved it to another thread.
        current: ScheduleRow | None = schedule
        while current is not None:
            thread = current.wake_thread
            async with self._threads[thread]:
                # Before the read: a chat deleted after it must not be remade.
                taken = time.monotonic()
                current = await self._reread(schedule)
                if current is not None and current.wake_thread == thread:
                    await self._wake_thread(current, taken)
                    return
        logger.info("schedule %s was deleted before its turn", schedule.id)

    async def _reread(self, schedule: ScheduleRow) -> ScheduleRow | None:
        """Load the schedule as it is now; None once it is deleted."""
        async with self._factory() as db:
            row = await db.get(ScheduleRow, schedule.id)
        if row is None or row.identity != schedule.identity:
            return None
        return row

    async def _wake_thread(self, schedule: ScheduleRow, taken: float) -> None:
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
                taken=taken,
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
        except ShieldedError:
            await self._tell_shielded(schedule)
            return
        except Exception:
            logger.exception(
                "schedule %s: clearing %s failed, firing without a refresh",
                schedule.id,
                schedule.wake_thread,
            )
            return
        if cleared:
            self._told.discard(_told_key(schedule))
        else:
            logger.warning(
                "schedule %s: %s is busy or stopped, firing without a refresh",
                schedule.id,
                schedule.wake_thread,
            )

    async def _tell_shielded(self, schedule: ScheduleRow) -> None:
        """Tell the owner, once, that a guard kept a schedule from its wipe."""
        text = (
            f"schedule #{schedule.id} ran without clearing {schedule.wake_thread}: "
            "it is guarded."
        )
        logger.warning(text)
        if self._notify is None or _told_key(schedule) in self._told:
            return
        try:
            recorded = await self._notify(text)
        except Exception:
            logger.exception("schedule %s: could not tell the owner", schedule.id)
            return
        if recorded:
            self._told.add(_told_key(schedule))

    async def _chat_of(self, schedule: ScheduleRow) -> str | None:
        """The chat that made the schedule, not a later one by the same name."""
        return await MessageStore(self._factory).chat_behind(
            schedule.wake_thread, schedule.created_at
        )

    async def _run_scheduled_command(
        self, thread: str | None, schedule_id: int, command: str
    ) -> None:
        """Run a command row on a shell of its own, with its chat's rights."""
        # The dedicated shell keeps scheduled work from mutating a
        # conversation's persistent shell (cwd, environment).
        if self._run_command is None:
            logger.error(
                "schedule %s has a command but no shell runner is wired", schedule_id
            )
            return
        result = await self._run_command(thread, schedule_id, command)
        logger.info("schedule %s command exit=%s", schedule_id, result.get("exit_code"))
