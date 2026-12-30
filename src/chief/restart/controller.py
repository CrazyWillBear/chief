"""The deferred restart: exec only once in-flight turns have committed."""

import asyncio
import logging
import os
import sys
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path

from chief.restart.notice import RestartNotice, write_restart_notice

logger = logging.getLogger(__name__)

# How long to let in-flight turns commit before restarting anyway. A stuck
# turn must not wedge the restart forever.
DRAIN_TIMEOUT_SECONDS = 30.0


class RestartController:
    """Restarts the daemon only once in-flight turns have committed.

    A restart is asked for *inside* a turn. Calling os.execv right then would
    make the process vanish before any turn persisted — the exchange that asked
    for it would be lost (the daemon reboots amnesiac and re-asks in a loop),
    and any *other* turn running concurrently would be killed uncommitted too.
    Instead the ``restart`` tool calls ``request`` mid-turn; the session brackets
    every turn with ``enter_turn`` / ``leave_turn``, and whoever ran the turn
    calls ``fire_if_requested`` once it is over (see
    :class:`~chief.agent.restart_gate.RestartAfter`). On a pending restart, new
    turns are held at ``enter_turn`` and the restart waits for the active turns
    to drain (bounded by a timeout) before exec'ing, so their transcripts reach
    disk first.
    """

    def __init__(
        self,
        restart: Callable[[], None] | None = None,
        drain_timeout: float = DRAIN_TIMEOUT_SECONDS,
        instance_dir: Path = Path("."),
    ) -> None:
        """Set up the controller.

        Args:
            restart: Performs the exec; defaults to :func:`restart_daemon`.
            drain_timeout: Seconds to let in-flight turns commit before exec'ing.
            instance_dir: The instance, where the restart notice is written.
        """
        self._restart = restart if restart is not None else restart_daemon
        self._drain_timeout = drain_timeout
        self._instance_dir = instance_dir
        self._notice: RestartNotice | None = None
        self._requested = False
        self._can_wait = False
        self._active = 0
        self._outside = 0
        self._admitting = asyncio.Event()
        self._admitting.set()  # open until a restart is requested
        self._idle = asyncio.Event()
        self._idle.set()  # set whenever no turn is active
        self._pre_restart: list[Callable[[], None]] = []

    def add_pre_restart(self, callback: Callable[[], None]) -> None:
        """Register a callback to run just before the exec, after the drain.

        It runs alongside the restart notice (the subagent pool records its live
        runs so each parent hears they died). A raising callback is logged, never
        allowed to stop the restart.

        Args:
            callback: Called with no arguments.
        """
        self._pre_restart.append(callback)

    def request(
        self, notice: RestartNotice | None = None, *, can_wait: bool = False
    ) -> None:
        """Mark a restart due and stop admitting new turns (tool side).

        Args:
            notice: The thread to report back to once the daemon is back up.
            can_wait: Whether work outside a turn that starts before the restart
                takes the request back. One that can't wait stays, whatever is
                asked for after it.
        """
        self._can_wait = can_wait and (self._can_wait or not self._requested)
        # The notice is held in memory and only written at the exec: the request
        # and the exec are a whole turn plus the drain apart, and a notice on
        # disk in between would be claimed by any unrelated reboot first.
        self._requested = True
        # A request without one must not cost an earlier thread its report.
        self._notice = notice or self._notice
        self._admitting.clear()

    async def enter_turn(self) -> None:
        """Hold the caller while a restart is pending, then register it as active.

        Registering makes the drain wait for this turn to commit.
        """
        await self._admitting.wait()
        self._active += 1
        self._idle.clear()

    def leave_turn(self) -> None:
        """Deregister a turn that has finished (and committed)."""
        self._active -= 1
        if self._active == 0:
            self._idle.set()

    @contextmanager
    def outside_turn(self) -> Iterator[None]:
        """Count work no turn waits for, so a restart lets it end like a turn.

        It is never held back: an approved call has its answer already. A restart
        that can wait is taken back instead, so no turn waits for this work either.
        """
        self._active += 1
        self._outside += 1
        if self._requested and self._can_wait:
            self._requested = False
            self._admitting.set()
            self._idle.set()  # wakes who waits to restart, and finds none is due
        self._idle.clear()
        try:
            yield
        finally:
            self._outside -= 1
            self.leave_turn()

    def requested(self) -> bool:
        """Say whether a restart is due."""
        return self._requested

    def busy(self) -> bool:
        """Say whether a turn, or work outside one, is running."""
        return self._active > 0

    def works_outside(self) -> bool:
        """Say whether work outside a turn is running, which nothing resumes."""
        return self._outside > 0

    async def fire_if_requested(self, drain: float | None = None) -> None:
        """If a restart is pending, wait for other turns to drain, then exec.

        Never returns when it restarts (``os.execv``). The drain is bounded: a
        turn that outlasts the timeout is left behind rather than blocking
        forever. A request fires once; if the exec fails, its error is raised
        and new turns are admitted again.

        Args:
            drain: Seconds to wait for the other turns, instead of the usual.
        """
        drain = self._drain_timeout if drain is None else drain
        if not self._requested:
            return
        if sys.exception() is not None:
            # Logged before the drain: another turn's exec, or a cancel, can end
            # this one there, before whoever catches the error can log it.
            logger.exception("the turn failed; restarting anyway")
        try:
            if self.busy():
                await asyncio.wait_for(self._idle.wait(), drain)
        except TimeoutError:
            logger.warning(
                "restart drain timed out after %.0fs; %d turn(s) still in flight",
                drain,
                self._active,
            )
        if not self._requested:
            return  # another turn fired it while this one waited
        self._requested = False
        try:
            self._exec()
        finally:
            self._admitting.set()  # only reached when the exec did not happen

    def _exec(self) -> None:
        """Run the hooks, write the notice, then restart."""
        for hook in self._pre_restart:
            try:
                hook()
            except Exception:
                logger.exception("pre-restart hook failed")
        if self._notice is not None:
            write_restart_notice(self._instance_dir, self._notice)
        self._restart()


def restart_daemon() -> None:
    """Replace this process with a fresh daemon (works under any supervisor)."""
    # -P: the working directory is the instance, which the sandboxed shell can
    # write, and ``-m`` would otherwise import from it first.
    os.execv(sys.executable, [sys.executable, "-P", "-m", "chief.entrypoint"])
