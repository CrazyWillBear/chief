"""The deferred restart: exec only once in-flight turns have committed."""

import asyncio
import logging
import os
import subprocess
import sys
import threading
import time
from collections.abc import Awaitable, Callable, Iterator
from contextlib import contextmanager
from pathlib import Path

from chief.restart.notice import RestartNotice, write_restart_notice

logger = logging.getLogger(__name__)


# How long to let in-flight turns commit before restarting anyway. A stuck
# turn must not wedge the restart forever.
DRAIN_TIMEOUT_SECONDS = 30.0
# How long the shells and MCP servers get to end before the exec.
CLOSE_TIMEOUT_SECONDS = 10.0
# How often to look whether an update still moves the code. Each look spawns git.
UPDATE_POLL_SECONDS = 1.0


async def _always_ready(_asked: bool) -> bool:
    return True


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

    A restart asked for while subagents run (see ``set_subagent_wait``) first
    waits for them, up to a limit, while turns are still admitted. Only then is
    it due. Until it is, ``holds_spawns`` refuses new subagents. ``now`` ends the
    wait, and ``close`` (a shutdown) cancels it for good. A wait only a handover
    asked for (``wanted``) ends once the desktop has closed, unless a restart has
    joined it.

    An update waits the same way (``wait_to_update``), and is installed at the end of
    the wait: the restart into it follows at once.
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
        self._wanted: Callable[[], bool] | None = None
        self._active = 0
        self._outside = 0
        # Of those outside, the calls that are over and wait for their outcome to be
        # stored, which a held message of the same chat can put off.
        self._storing = 0
        #: For ``between_turns``: a change is due, and the door no turn passes shut.
        self.changing = False
        self.door = asyncio.Event()
        self.door.set()
        self._admitting = asyncio.Event()
        self._admitting.set()  # open until a restart is requested
        self._idle = asyncio.Event()
        self._idle.set()  # set whenever no turn is active
        self._pre_restart: list[Callable[[], None]] = []
        self._closers: list[Callable[[], Awaitable[None]]] = []
        self._firing = asyncio.Lock()
        self._listing: Callable[[], str] = lambda: ""
        self._limit = 0.0
        self._answering: Callable[[], bool] = lambda: False
        self._updating: Callable[[], bool] = lambda: False
        self._ready: Callable[[bool], Awaitable[bool]] = _always_ready
        self._waiting = False
        self._install: Callable[[], Awaitable[bool]] | None = None
        self._restart_asked = False
        self._cut_short = False
        self._installing = 0
        self._closed = False
        self._task: asyncio.Task[None] | None = None
        self._unattended: set[asyncio.Task[None]] = set()

    def set_subagent_wait(
        self,
        listing: Callable[[], str],
        limit: float,
        *,
        answering: Callable[[], bool],
        updating: Callable[[], bool],
        ready: Callable[[bool], Awaitable[bool]],
    ) -> None:
        """Let a restart wait for running subagents.

        Args:
            listing: Describes the running subagents; empty when none runs.
            limit: Seconds a restart waits at most; 0 never waits.
            answering: Says whether an answer is still being sent.
            updating: Says whether an update is moving the code.
            ready: Says whether chief can still start from its config, given
                whether the owner asked for the restart. A restart that cannot is
                abandoned, and the owner told.
        """
        self._listing = listing
        self._limit = limit
        self._answering = answering
        self._updating = updating
        self._ready = ready

    def add_pre_restart(self, callback: Callable[[], None]) -> None:
        """Register a callback to run just before the exec, after the drain.

        It runs alongside the restart notice (the subagent pool records its live
        runs so each parent hears they died). A raising callback is logged, never
        allowed to stop the restart.

        Args:
            callback: Called with no arguments.
        """
        self._pre_restart.append(callback)

    def add_closer(self, close: Callable[[], Awaitable[None]]) -> None:
        """Register what ends and collects child processes, once the turns drained.

        The exec keeps the process, and so its children, but the new program knows
        none of them. A closer that raises or hangs is logged and left behind.

        Args:
            close: Ends the children; called with no arguments.
        """
        self._closers.append(close)

    def request(
        self,
        notice: RestartNotice | None = None,
        *,
        can_wait: bool = False,
        now: bool = False,
        wanted: Callable[[], bool] | None = None,
    ) -> str:
        """Ask for a restart (tool side), waiting for running subagents first.

        While subagents run, the restart waits for them (up to the limit) and
        turns are still admitted; it is not due until then. A request that joins
        a wait keeps its deadline and the first report. An update that waits is
        installed first, even with ``now``.

        Args:
            notice: The thread to report back to once the daemon is back up.
            can_wait: Whether work outside a turn that starts before the restart
                takes the request back. One that can't wait stays, whatever is
                asked for after it.
            now: End any wait, and restart once the current turn is over.
            wanted: Says whether the restart is still wanted, for a handover; it
                is checked before the exec, and a wait is dropped once it is not.
                A request that joins the wait without one makes the wait stay.

        Returns:
            Empty once the restart is due; otherwise what it waits for, for the
            reply to the owner.
        """
        if self._closed:
            return ""
        pending = self._requested or self._waiting
        self._can_wait = can_wait and (self._can_wait or not pending)
        self._wanted = wanted if not pending or self._wanted is not None else None
        # A request without one must not cost an earlier thread its report.
        self._notice = (
            (self._notice or notice) if self._waiting else (notice or self._notice)
        )
        self._restart_asked = True
        if self._install is not None:
            self._cut_short = self._cut_short or now
            return f"{self._waits_for()}\nThe update that waits is installed first."
        if self._must_wait(now):
            self._start_wait()
            return self._waits_for()
        self._end_wait()
        self._mark_due()
        return ""

    def wait_to_update(
        self, install: Callable[[], Awaitable[bool]], *, now: bool = False
    ) -> str:
        """Have an update wait for running subagents, then install it.

        It joins a wait under way, whose restart then comes after it. Of several
        updates only the first is installed.

        Args:
            install: Installs the update and reports it, and asks for the restart into
                it; returns whether it moved the code.
            now: End any wait.

        Returns:
            What the update waits for; empty when it need not wait and ``install`` was
            not taken: the caller then installs it at once (see ``installing``).
        """
        if self._closed:
            return "only if asked again once chief is back up: it is stopping."
        if not self._waiting and not self._must_wait(now):
            return ""
        # A restart asked for goes ahead even if the update is refused. A handover
        # doesn't: it asks again by itself.
        self._restart_asked = (
            self._waiting and self._restart_asked and self._wanted is None
        )
        self._can_wait = False
        self._wanted = None
        self._install = self._install or install
        self._start_wait()
        self._cut_short = self._cut_short or now
        return self._waits_for()

    def _must_wait(self, now: bool) -> bool:
        """Say whether subagents run that a request made now has to wait for."""
        return not (now or self._requested or not self._limit or not self._listing())

    def _start_wait(self) -> None:
        """Start a subagent wait, unless one is under way."""
        if not self._waiting:
            self._waiting = True
            self._cut_short = False
            self._task = asyncio.create_task(self._after_subagents())

    def _waits_for(self) -> str:
        """Phrase what the wait under way is for."""
        listing = "" if self._cut_short else self._listing()
        if not listing:
            return "right away: the wait for subagents is over."
        return (
            f"once these subagents finish, or {self._limit / 60:g} minutes after "
            f"the first request at most:\n{listing}"
        )

    def _end_wait(self) -> None:
        """Stop a subagent wait, if one is under way."""
        if self._waiting:
            self._waiting = False
            if self._task is not None:
                self._task.cancel()

    def withdraw(self) -> None:
        """Drop a wait that only a handover asked for, once the desktop has closed."""
        if self._wanted is not None:
            self._end_wait()

    def _mark_due(self) -> None:
        # The notice is held in memory and only written at the exec: the request
        # and the exec are a whole turn plus the drain apart, and a notice on
        # disk in between would be claimed by any unrelated reboot first.
        self._requested = True
        self._admitting.clear()

    async def _after_subagents(self) -> None:
        """Run what waits once the subagents are gone: an update, then the restart."""
        try:
            try:
                async with asyncio.timeout(self._limit):
                    while self._listing() and not self._cut_short:
                        await asyncio.sleep(0.1)
            except TimeoutError:
                logger.warning("restart goes ahead with subagents still running")
            await self._wait_out_update()
            due = await self._settle()
            while self._install is not None:  # it joined during the checks
                due = await self._settle()
            self._waiting = False
            if due:
                self._mark_due()
                await self.fire_once_answered(self._answering)
        except Exception:
            self._waiting = False
            logger.exception("restart wait failed")

    async def _settle(self) -> bool:
        """Install a waiting update; say whether a restart is due after the wait."""
        if self._install is not None:
            try:
                if await self._install():  # kept meanwhile, so that others join it
                    return True
            finally:
                self._install = None
        if not self._restart_asked:
            return False  # only the update waited, and it moved nothing
        if not await self._ready(not self._can_wait):
            self._notice = None
            return False
        # The desktop may have closed during the wait. A restart that joined the
        # wait since has cleared `_wanted`, and then the wait stays.
        wanted = self._wanted
        if wanted is not None and not await asyncio.to_thread(wanted):
            if self._wanted is not None:
                return False
        # Work outside a turn puts the desktop handover off, and it asks again.
        return not (self._can_wait and self.works_outside())

    async def _wait_out_update(self) -> bool:
        """Hold while an update moves the code; say whether it had to.

        An exec mid-sync leaves a release half installed, so every exec waits here,
        however its restart was asked for. The probe runs in a thread: it spawns git.
        """
        held = False
        while (self._requested or self._waiting) and await asyncio.to_thread(
            self._updating
        ):
            held = True
            await asyncio.sleep(UPDATE_POLL_SECONDS)
        return held

    async def fire_once_answered(
        self, answering: Callable[[], bool], within: float = DRAIN_TIMEOUT_SECONDS
    ) -> None:
        """Fire a due restart once its turns are over and their answers sent.

        Args:
            answering: Says whether an answer is still being sent.
            within: Seconds to wait for that, then fire regardless.
        """
        cut = time.monotonic() + within
        # A turn is over before its answer is sent.
        while (
            self._requested and (self.busy() or answering()) and time.monotonic() < cut
        ):
            await asyncio.sleep(0.1)
        await self.fire_if_requested(drain=0)

    def waiting(self) -> bool:
        """Say whether a restart or an update is waiting for running subagents."""
        return self._waiting

    def holds_spawns(self) -> bool:
        """Say whether a restart or update is pending, so no new subagent may start."""
        return self.leaving() or self.changing

    def leaving(self) -> bool:
        """Say whether a restart, an update or a shutdown is pending."""
        pending = self._waiting or self._requested or self._installing > 0
        return pending or self._closed

    def calls_running(self) -> bool:
        """Say whether a turn or a call runs; not one whose outcome is being stored."""
        return self._active > self._storing

    def subagents(self) -> str:
        """Describe the running subagents; empty when none runs."""
        return self._listing()

    def limits(self) -> tuple[float, float]:
        """The seconds to wait at most for subagents, and then for turns."""
        return self._limit, self._drain_timeout

    async def startable(self) -> bool:
        """Say whether chief can still start from its config, before a handover."""
        return await self._ready(False)

    def close(self) -> None:
        """Cancel any restart for good: a shutdown never execs."""
        # Admission stays as it is: a turn held by a pending restart is left for
        # the next boot to replay, not started while chief goes down.
        self._closed = True
        if self._task is not None:
            self._task.cancel()
        self._waiting = self._requested = False

    async def enter_turn(self) -> None:
        """Hold the caller while a restart or a change is due, then count it as active.

        Registering makes the drain wait for this turn to commit.
        """
        while not (self._admitting.is_set() and self.door.is_set()):
            await self._admitting.wait()
            await self.door.wait()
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

    @contextmanager
    def closing_card(self) -> Iterator[Callable[[], None]]:
        """Count a closed card's call as work outside a turn, then fire its restart.

        If the call asked for one, no turn is sure to fire it: a message the restart
        holds can be ahead of the outcome's turn, or the chat gone. One that was due
        before is fired by whoever asked, once that turn has ended.

        Yields:
            To be called once the call is over and only its outcome is left to store:
            a change between turns (``between_turns``) doesn't wait for that.
        """
        over = False

        def ran() -> None:
            nonlocal over
            self._storing += not over
            over = True

        with self.outside_turn():
            due_already = self._requested  # after it took back one that can wait
            try:
                yield ran
            finally:
                self._storing -= over
        if self._requested and not due_already:
            task = asyncio.create_task(self._fire_unattended())
            self._unattended.add(task)
            task.add_done_callback(self._unattended.discard)

    async def _fire_unattended(self) -> None:
        """Fire a due restart that no turn may fire; a failure is only logged."""
        try:
            await self.fire_once_answered(self._answering)
        except Exception:
            logger.exception("the restart failed")

    @contextmanager
    def installing(self) -> Iterator[None]:
        """Count an update as work outside a turn, and hold new subagents back."""
        self._installing += 1
        try:
            with self.outside_turn():
                yield
        finally:
            self._installing -= 1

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
        forever. An update still moving the code holds the exec, however the
        restart was asked for. A request fires once; if the exec fails, its error
        is raised and new turns are admitted again.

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
        await self._settle_work(drain)
        async with self._firing:
            if not self._requested:
                return  # another turn fired it while this one waited
            # Nothing takes the restart back from here on: its children are ending.
            self._can_wait = False
            was_idle = not self.busy()
            await self._close_children()
            # Work outside a turn, so an update too, may have started meanwhile. What
            # outlasted its wait above gets no second one.
            await self._settle_work(self._drain_timeout if was_idle else 0)
            if not self._requested:
                return  # a shutdown cancelled it
            self._requested = False
            try:
                self._exec()
            finally:
                self._admitting.set()  # only reached when the exec did not happen

    async def _settle_work(self, drain: float) -> None:
        """Wait for the active turns, up to ``drain`` seconds, and for any update."""
        await self._drain(drain)
        # A turn that ran the update is still committing when the update ends, and
        # another update can start while it does: hold again until none runs.
        while await self._wait_out_update():
            await self._drain(self._drain_timeout)

    async def _close_children(self) -> None:
        """End and collect the child processes chief started."""
        for close in self._closers:
            try:
                async with asyncio.timeout(CLOSE_TIMEOUT_SECONDS):
                    await close()
            except Exception:
                logger.exception("could not end every child before the restart")

    async def _drain(self, drain: float) -> None:
        """Wait up to ``drain`` seconds for the active turns to end."""
        try:
            if self.busy():
                await asyncio.wait_for(self._idle.wait(), drain)
        except TimeoutError:
            logger.warning(
                "restart drain timed out after %.0fs; %d turn(s) still in flight",
                drain,
                self._active,
            )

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


def collect_leftovers() -> None:
    """Collect the children a restart in place left running, each as it ends.

    Call it before this process starts a child: what it lists is then the last
    program's, so the exit status of its own children is never taken from it.
    """
    try:
        listed = subprocess.run(
            ["/bin/ps", "-A", "-o", "pid=", "-o", "ppid="],
            capture_output=True,
            text=True,
            timeout=10,
            check=True,
        ).stdout
    except (OSError, subprocess.SubprocessError):
        logger.exception("could not look for children the last chief left")
        return
    for row in listed.splitlines():
        pid, parent = map(int, row.split())
        if parent == os.getpid() and _runs_still(pid):
            # Its own thread, which waits for this one alone. A daemon thread, so it
            # never holds up a stop.
            threading.Thread(target=os.waitpid, args=(pid, 0), daemon=True).start()


def _runs_still(pid: int) -> bool:
    """Say whether a child runs, collecting it if it has ended."""
    try:
        return os.waitpid(pid, os.WNOHANG) == (0, 0)
    except ChildProcessError:
        return False  # the ps that listed itself
