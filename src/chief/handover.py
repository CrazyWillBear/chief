"""Taking turns between the two jobs a Mac's chief can have.

iMessage and a visible browser need chief's desktop, which is only there once
somebody opened it. So chief starts with the Mac in one launchd job, without those
two, and a second job starts when its desktop opens. Exactly one of them runs chief:
the one that holds the instance lock. The first gives way to the second with an
ordinary restart (:mod:`.restart.give_way`), and takes over again when it ends.

Loaded before a broken release can be reverted, so it imports next to nothing.
"""

import os
import subprocess
import time
from collections.abc import Callable
from pathlib import Path
from typing import TextIO

from chief.instance_lock import AlreadyRunning, acquire_instance_lock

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

#: Below the instance: the lock, holding the job that has it; a file the desktop's job
#: touches while it waits; and why chief last failed to start there.
LOCK = Path("data/chief.lock")
WAITING = Path("data/desktop_waiting")
FAILURE = Path("data/desktop_failure")
#: How long the first job keeps chief after such a failure.
RETRY_SECONDS = 600.0
_POLL_SECONDS = 0.5
_WAITING_SECONDS = 5.0


def desktop_closed() -> bool:
    """Say whether this chief runs without its desktop, and is to have one."""
    return os.environ.get(JOB_ENV) == BOOT


def desktop_note() -> str:
    """Tell the model what a closed desktop means for it; nothing otherwise."""
    if not desktop_closed():
        return ""
    return (
        f"\n\n{DESKTOP_CLOSED} It is closed now. Texts you send wait until then and "
        "go out by themselves, so don't send one twice."
    )


def desktop_job_runs() -> bool:
    """Ask launchd whether chief's job in its own desktop runs."""
    job = f"gui/{os.getuid()}/{LAUNCHD_LABEL}"
    done = subprocess.run(
        ["/bin/launchctl", "print", job], capture_output=True, text=True, check=False
    )
    return done.returncode == 0 and "state = running" in done.stdout


def desktop_failure(instance: Path) -> str | None:
    """Read why chief could not start in its desktop, if that was just now.

    Args:
        instance: The instance directory.

    Returns:
        The reason, or None.
    """
    note = instance / FAILURE
    try:
        recent = time.time() - note.stat().st_mtime < RETRY_SECONDS
        return note.read_text() if recent else None
    except FileNotFoundError:
        return None


def note_desktop_failure(instance: Path, reason: str) -> None:
    """Keep chief out of its desktop for a while, if this is the job there.

    Without it the two jobs would swap for as long as the desktop's keeps failing.

    Args:
        instance: The instance directory.
        reason: What went wrong.
    """
    if os.environ.get(JOB_ENV) == DESKTOP:
        (instance / FAILURE).write_text(reason)


def desktop_wants_chief(instance: Path) -> bool:
    """Say whether chief waits in its desktop, loaded and ready to take over.

    Its job running is not enough: that can be half a minute early on a busy Mac.

    Args:
        instance: The instance directory.
    """
    try:
        waited = time.time() - (instance / WAITING).stat().st_mtime
    except FileNotFoundError:
        return False
    ready = waited < _WAITING_SECONDS and desktop_failure(instance) is None
    # The file outlives a process that was killed.
    return ready and desktop_job_runs()


def running_job(instance: Path) -> str:
    """Name the job that last got to run chief.

    Args:
        instance: The instance directory.

    Returns:
        ``"boot"``, ``"desktop"``, or nothing for a chief with one job.
    """
    try:
        return (instance / LOCK).read_text()
    except FileNotFoundError:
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
    while True:
        try:
            lock = acquire_instance_lock(instance / LOCK)
        except AlreadyRunning:
            if not job:
                raise
        else:
            failed = desktop_failure(instance) is not None
            if job != BOOT or failed or not desktop_job_runs():
                if job == DESKTOP:
                    (instance / WAITING).unlink(missing_ok=True)
                if waited:
                    restart()
                lock.write(job)
                lock.flush()
                return lock
            lock.close()
        waited = True
        if job == DESKTOP:
            (instance / WAITING).touch()
        sleep(_POLL_SECONDS)
