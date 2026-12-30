"""Single-instance guard: an flock the daemon holds for its whole life.

A second ``chief run`` / launchd job pointing at the same data dir fails to
acquire and refuses to start, instead of quietly double-polling ``chat.db`` and
answering every iMessage twice (the double-send). The lock is an advisory
``flock`` on ``<data_dir>/chief.lock``; the OS drops it when the holding process
exits — SIGKILL, crash, or the restart execv that replaces the image — so a
dead daemon never wedges the next boot (no stale-PID liveness dance).
"""

import fcntl
import os
import stat
import time
from pathlib import Path
from typing import TextIO


class AlreadyRunning(RuntimeError):
    """Raised when another daemon already holds the instance lock."""


def acquire_instance_lock(lock_path: Path) -> TextIO:
    """Take the single-instance flock.

    Args:
        lock_path: Lock file; its directory is created if missing.

    Returns:
        The held file handle. Keep it alive for the process's whole life:
        closing it (or the process exiting) releases the lock.

    Raises:
        AlreadyRunning: If another process already holds the lock.
    """
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    while True:
        handle = _open(lock_path)
        try:
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            handle.close()
            raise AlreadyRunning(f"another chief instance holds {lock_path}") from exc
        if _is_only_name(handle, lock_path):
            handle.truncate(0)
            return handle
        handle.close()


def _open(lock_path: Path) -> TextIO:
    """Open the lock file itself, never what something put in its place leads to."""
    try:
        if not stat.S_ISREG(lock_path.lstat().st_mode):
            _move_aside(lock_path)
    except FileNotFoundError:
        pass
    # Not truncated: the holder's words stay. Not blocking: it could be a pipe by now.
    flags = os.O_RDWR | os.O_APPEND | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK
    return os.fdopen(os.open(lock_path, flags, 0o600), "a")


def _is_only_name(handle: TextIO, lock_path: Path) -> bool:
    """Say whether the locked file is the one at the path, and nothing else's too."""
    held = os.fstat(handle.fileno())
    try:
        there = lock_path.lstat()
    except FileNotFoundError:
        return False
    if (held.st_dev, held.st_ino) != (there.st_dev, there.st_ino):
        return False  # another job replaced it meanwhile
    if held.st_nlink > 1:
        _move_aside(lock_path)
        return False
    return True


def _move_aside(lock_path: Path) -> None:
    # A new name each time: a folder could be in the way of a known one.
    aside = f"{lock_path.name}.not-a-lock-{time.time_ns()}"
    lock_path.replace(lock_path.with_name(aside))
