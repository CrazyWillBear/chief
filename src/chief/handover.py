"""Taking turns between the two jobs a Mac's chief can have.

iMessage and a visible browser need chief's desktop, which is only there once
somebody opened it. So chief starts with the Mac in one launchd job, without those
two, and a second job starts when its desktop opens. Exactly one of them runs chief:
the one that holds the instance lock. The first gives way to the second with an
ordinary restart (:mod:`.restart.give_way`), and takes over again when it ends.

Loaded before a broken release can be reverted, so it imports next to nothing.
"""

import contextlib
import logging
import os
import stat
import subprocess
import time
from collections.abc import Callable
from pathlib import Path
from typing import TextIO

from chief.instance_lock import AlreadyRunning, acquire_instance_lock

logger = logging.getLogger(__name__)

LAUNCHD_LABEL = "com.chief.daemon"
#: Which of the two jobs this process is; unset where chief has only one.
JOB_ENV = "CHIEF_JOB"
BOOT = "boot"
DESKTOP = "desktop"

#: What chief and its owner are told while the desktop is closed.
DESKTOP_CLOSED = (
    "Chief can't use a browser or iMessage until chief's desktop is logged in, at "
    "the Mac or over VNC."
)

#: Below the instance: the lock, holding the job that has it, and a folder for what one
#: job or ``chief status`` reads of the other. Chief's shell can't write either, nor
#: read the lock (``boot/walls.py``).
LOCK = Path("data/chief.lock")
STATE = Path("data/state")
#: Touched by the desktop's job while it waits.
WAITING = STATE / "desktop_waiting"
_POLL_SECONDS = 0.5
_WAITING_SECONDS = 5.0
#: How long the first job leaves a free lock to the desktop's, which may hang.
_ASIDE_SECONDS = 20.0
#: How often a wait that should have ended is logged.
_LONG_WAIT_SECONDS = 60.0
#: Set for the restart after that wait, which must not begin it again.
_DUE_ENV = "CHIEF_JOB_DUE"
#: What concerns only this process, not what it starts.
JOB_ENVS = (JOB_ENV, _DUE_ENV)


def desktop_closed() -> bool:
    """Say whether this chief runs without its desktop, and is to have one."""
    return os.environ.get(JOB_ENV) == BOOT


def desktop_note() -> str:
    """Tell the model what a closed desktop means for it; nothing otherwise."""
    if not desktop_closed():
        return ""
    return (
        f"\n\n{DESKTOP_CLOSED} It is closed now. Texts you send the owner wait "
        "until then and go out by themselves, so don't send one twice. Texts to "
        "anyone else fail."
    )


def desktop_job_runs() -> bool:
    """Ask launchd whether chief's job in its own desktop runs."""
    job = f"gui/{os.getuid()}/{LAUNCHD_LABEL}"
    done = subprocess.run(
        ["/bin/launchctl", "print", job], capture_output=True, text=True, check=False
    )
    return done.returncode == 0 and "state = running" in done.stdout


def desktop_wants_chief(instance: Path) -> bool:
    """Say whether chief waits in its desktop, loaded and ready to take over.

    Its job running is not enough: that can be half a minute early on a busy Mac.

    Args:
        instance: The instance directory.
    """
    try:
        waited = time.time() - (instance / WAITING).lstat().st_mtime
    except OSError:
        return False
    # The file outlives a process that was killed.
    return 0 <= waited < _WAITING_SECONDS and desktop_job_runs()


def running_job(instance: Path) -> str:
    """Name the job that last got to run chief.

    Args:
        instance: The instance directory.

    Returns:
        ``"boot"``, ``"desktop"``, or nothing for a chief with one job.
    """
    lock = instance / LOCK
    try:
        return lock.read_text() if stat.S_ISREG(lock.lstat().st_mode) else ""
    except (OSError, ValueError):
        return ""


def take_turn(
    instance: Path,
    restart: Callable[[], None],
    sleep: Callable[[float], None] = time.sleep,
) -> TextIO:
    """Take the instance lock, waiting for it where chief has two jobs.

    Args:
        instance: The instance directory.
        restart: Replaces this process, after a wait: an update may have changed
            the code since it was loaded.
        sleep: Pause between tries; replaceable in tests.

    Returns:
        The held lock. Keep it alive for the process's whole life.

    Raises:
        AlreadyRunning: Another chief runs, and this is not one of two jobs.
    """
    job = os.environ.get(JOB_ENV, "")
    waited = False
    due = os.environ.pop(_DUE_ENV, None) is not None
    free_since: float | None = None
    log_at = time.monotonic() + _LONG_WAIT_SECONDS
    while True:
        try:
            lock = acquire_instance_lock(instance / LOCK)
        except AlreadyRunning:
            if not job:
                raise
            free_since = None
            if time.monotonic() > log_at:
                log_at += _LONG_WAIT_SECONDS
                # The first job waits for as long as the desktop is open.
                if job == DESKTOP or not desktop_job_runs():
                    logger.warning("the job %r still waits for chief's lock", job)
        else:
            now = time.monotonic()
            free_since = now if free_since is None else free_since
            if job == BOOT and not due and now - free_since > _ASIDE_SECONDS:
                logger.warning("chief's job in its desktop runs, but not chief")
                os.environ[_DUE_ENV] = "1"
                due = True
            if job != BOOT or due or not desktop_job_runs():
                break
            lock.close()
        waited = True
        if job == DESKTOP:
            _say_waiting(instance / WAITING)
        sleep(_POLL_SECONDS)
    if job == DESKTOP:
        with contextlib.suppress(OSError):
            (instance / WAITING).unlink()
    if waited:
        restart()
    lock.write(job)
    lock.flush()
    return lock


def _say_waiting(path: Path) -> None:
    """Renew the time on the file, opening nothing that is already there."""
    try:
        os.utime(path, follow_symlinks=False)
    except FileNotFoundError:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.touch(exist_ok=False)
