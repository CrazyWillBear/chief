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

#: Below the instance: the lock, holding the job that has it, and why chief last
#: failed to start in its desktop.
LOCK = Path("data/chief.lock")
FAILURE = Path("data/desktop_failure")
#: How long the first job keeps chief after such a failure.
RETRY_SECONDS = 600.0
_POLL_SECONDS = 0.5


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
    """Say whether chief should run in its desktop now, rather than here.

    Args:
        instance: The instance directory.
    """
    return desktop_failure(instance) is None and desktop_job_runs()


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
            if job != BOOT or not desktop_wants_chief(instance):
                if waited:
                    restart()
                lock.write(job)
                lock.flush()
                return lock
            lock.close()
        waited = True
        sleep(_POLL_SECONDS)
