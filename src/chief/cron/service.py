"""Cron service: persists schedules and wakes the agent when they fire."""

import asyncio
import logging
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

from sqlalchemy import select

from chief.adapters.base import HandleMessage
from chief.cron.firing import ClearSession, Firing, NotifyOwner, RunCommand
from chief.cron.timing import QuietHours, next_fire, utcnow, validate_spec
from chief.persistence.db import SessionFactory
from chief.persistence.models import ScheduleRow, Stored
from chief.persistence.stopping import end_tasks
from chief.persistence.store import MessageStore
from chief.wake_target import (
    RetargetStatus,
    delete_row,
    find_row,
    repoint,
    waking,
)

logger = logging.getLogger(__name__)

# How often the loop re-reads schedules while idle, so new ones are noticed.
DEFAULT_POLL_SECONDS = 30.0


@dataclass
class _Clock:
    """Where one schedule stands: when its next fire counts from, and its last run."""

    # Last fire, or creation, or first sighting after a boot, so restarts don't
    # replay missed fires.
    anchor: datetime
    run: asyncio.Task[None] | None = None


class CronService:
    """Runs the schedule loop; schedules live in the database."""

    def __init__(
        self,
        factory: SessionFactory,
        wake: HandleMessage,
        quiet: QuietHours | None = None,
        poll_seconds: float = DEFAULT_POLL_SECONDS,
        run_command: RunCommand | None = None,
        clear_session: ClearSession | None = None,
        notify: NotifyOwner | None = None,
        on_delete: Callable[[int], None] = lambda schedule_id: None,
    ) -> None:
        """Set up the service; nothing runs until :meth:`start`.

        Args:
            factory: Database session factory.
            wake: Runs the woken session's turn.
            quiet: Quiet hours that defer prompt schedules; None for none.
            poll_seconds: Longest the loop sleeps before re-reading schedules.
            run_command: Runs a command schedule; without it none can fire.
            clear_session: Wipes a fresh schedule's target transcript.
            notify: Tells the owner of a wipe that a guard prevented.
            on_delete: Told the id of each schedule that is deleted.
        """
        self._factory = factory
        self.store = MessageStore(factory)  # the tool resolves wake targets here
        self._firing = Firing(factory, wake, run_command, clear_session, notify)
        self._quiet = quiet
        self._on_delete = on_delete
        self._poll = poll_seconds
        self._task: asyncio.Task[None] | None = None
        self._clocks: dict[int, _Clock] = {}
        self._runs: set[asyncio.Task[None]] = set()
        self._ending: set[asyncio.Task[None]] = set()  # what ends forgotten runs

    def set_quiet(self, quiet: QuietHours | None) -> None:
        """Change the quiet hours, from the next look at the schedules on.

        Args:
            quiet: The window; None for none.
        """
        self._quiet = quiet

    def start(self) -> None:
        """Start the schedule loop."""
        self._task = asyncio.create_task(self._loop())

    async def stop(self) -> None:
        """Cancel the schedule loop and every running schedule, and wait for them."""
        if self._task is not None:
            await end_tasks([self._task])
        await end_tasks(self._runs)
        await end_tasks(self._ending)

    async def create(
        self,
        *,
        description: str,
        spec: str,
        wake_channel: str,
        wake_thread: str,
        prompt: str = "",
        command: str | None = None,
        fresh: bool = False,
        made_by: str | None = None,
    ) -> int:
        """Persist a new schedule.

        Args:
            description: What the schedule is for.
            spec: A 5-field cron spec or ``@every <seconds>``.
            wake_channel: Channel of the session a prompt schedule wakes.
            wake_thread: Thread of the session a prompt schedule wakes.
            prompt: What to do each time it fires.
            command: Shell command to run instead of waking a session.
            fresh: Wipe the target session's transcript before each fire.
            made_by: The thread that asked for it, if any; it is told when the
                schedule ends with a deleted chat.

        Returns:
            The new schedule's id.

        Raises:
            ValueError: If ``spec`` cannot be scheduled.
        """
        validate_spec(spec)
        if fresh and command:
            raise ValueError("a command schedule wakes no session to refresh")
        async with self._factory() as db:
            row = ScheduleRow(
                description=description,
                spec=spec,
                wake_channel=wake_channel,
                wake_thread=wake_thread,
                prompt=prompt,
                command=command or None,
                fresh=fresh,
                made_by=made_by,
            )
            db.add(row)
            await db.flush()
            # sqlite hands a deleted schedule's id out again, and its clock would
            # come along. Set before the commit, so no tick sees the row without.
            self._clocks[row.id] = _Clock(utcnow())
            await db.commit()
            return row.id

    async def find(self, schedule_id: int) -> ScheduleRow | None:
        """Load a schedule, enabled or not.

        Args:
            schedule_id: The schedule.
        """
        return await find_row(self._factory, ScheduleRow, schedule_id)

    async def retarget(
        self,
        schedule_id: int,
        target: str | None,
        default_channel: str,
        default_thread: str,
        stored: Stored | None = None,
    ) -> tuple[RetargetStatus, str]:
        """Re-point a prompt schedule's wake.

        Args:
            schedule_id: The schedule to re-point.
            target: Thread key of the session to wake; None for the default.
            default_channel: Channel used when ``target`` is None.
            default_thread: Thread used when ``target`` is None.
            stored: What the owner was shown the schedule holds, if they were asked.

        Returns:
            The status and the new wake thread (empty unless ``"ok"``).
        """
        async with self._factory() as db:
            row = await db.get(ScheduleRow, schedule_id)
            if row is not None and row.command:  # command rows wake no session
                return "command", ""
            if row is not None and row.fresh:
                resolved = await self.store.resolve_wake_target(
                    target, default_channel, default_thread
                )
                if resolved is not None and resolved[1] == default_thread:
                    return "fresh-self", ""
                if resolved is not None and await self.store.shielded(resolved[1]):
                    return "shielded", ""
            return await repoint(
                db, self.store, row, target, default_channel, default_thread, stored
            )

    async def list_enabled(self) -> list[ScheduleRow]:
        """List the enabled schedules in id order.

        Returns:
            The schedule rows.
        """
        async with self._factory() as db:
            rows = await db.scalars(
                select(ScheduleRow).where(ScheduleRow.enabled).order_by(ScheduleRow.id)
            )
            return list(rows)

    async def is_fresh(self, schedule_id: Any) -> bool:
        """Say whether an enabled schedule wipes its target before each fire.

        Args:
            schedule_id: The id the model passed, unchecked.

        Returns:
            True for an enabled fresh schedule with that id.
        """
        rows = await self.list_enabled()
        return any(row.id == schedule_id and row.fresh for row in rows)

    async def delete(self, schedule_id: int) -> bool:
        """Delete a schedule.

        Args:
            schedule_id: The schedule to delete.

        Returns:
            True if it existed.
        """
        deleted = await delete_row(self._factory, ScheduleRow, schedule_id)
        if deleted:
            self._on_delete(schedule_id)
        return deleted

    def forget(self, rows: Sequence[ScheduleRow]) -> None:
        """Forget schedules that their chat's delete ended, and stop their commands.

        A command that is running is ended, and one not yet running never starts.
        The cancel waits for a run to leave the database, so it follows in a task of
        its own. A prompt run goes on: cancelling a turn could replay it at boot.

        Args:
            rows: The schedules that ended, as the store deleted them.
        """
        runs: list[asyncio.Task[None]] = []
        for row in rows:
            clock = self._clocks.pop(row.id, None)
            if row.command and clock is not None and clock.run is not None:
                runs.append(clock.run)
            self._on_delete(row.id)
        if runs:
            ending = asyncio.create_task(end_tasks(runs))
            self._ending.add(ending)
            ending.add_done_callback(self._ending.discard)

    async def delete_waking(self, thread_key: str) -> None:
        """Delete every schedule that wakes a session.

        Args:
            thread_key: The session, which is to be woken no more.
        """
        for row_id in await waking(self._factory, ScheduleRow, thread_key):
            await self.delete(row_id)

    async def _loop(self) -> None:
        while True:
            try:
                delay = await self._tick()
            except asyncio.CancelledError:
                raise
            except Exception:
                # One bad tick — a schema skew after an upgrade, a transient DB
                # error — must not silently kill the loop and stop every
                # schedule until the daemon restarts. Log it and retry.
                logger.exception("schedule tick failed; retrying")
                delay = self._poll
            delay = min(delay, self._poll)
            if self._runs:
                # A run that ends may be due again already.
                await asyncio.wait(
                    self._runs, timeout=delay, return_when=asyncio.FIRST_COMPLETED
                )
            else:
                await asyncio.sleep(delay)

    async def _tick(self) -> float:
        """Start everything due now; return seconds until the next fire."""
        now = utcnow()
        soonest = self._poll
        for schedule in await self.list_enabled():
            try:
                fire = self._advance(schedule, now)
            except Exception:
                # A row whose spec predates validation (or was written by hand)
                # raises every tick. Skipping it keeps one poison row from
                # starving every schedule after it in the list.
                logger.exception("schedule %s skipped: %s", schedule.id, schedule.spec)
                continue
            soonest = min(soonest, (fire - now).total_seconds())
        return max(soonest, 0.01)

    def _advance(self, schedule: ScheduleRow, now: datetime) -> datetime:
        """Start ``schedule`` if it is due; return when to look at it next."""
        clock = self._clocks.setdefault(schedule.id, _Clock(now))
        # Quiet hours protect the owner's attention; a silent command has none
        # to protect, so only prompt rows defer.
        quiet = None if schedule.command else self._quiet
        fire = next_fire(schedule.spec, clock.anchor, quiet)
        if fire > now:
            return fire
        if clock.run is not None and not clock.run.done():
            # Still due when its last run ends, which wakes the loop.
            return now + timedelta(seconds=self._poll)
        clock.anchor = now
        clock.run = asyncio.create_task(
            # Forgetting a schedule drops its clock; a reused id gets another.
            self._firing.run(schedule, lambda: self._clocks.get(schedule.id) is clock)
        )
        self._runs.add(clock.run)
        clock.run.add_done_callback(self._runs.discard)
        return next_fire(schedule.spec, now, quiet)
