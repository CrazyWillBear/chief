"""The pending-update marker: a release is on trial until a boot proves it.

``update`` leaves the marker. The entrypoint calls :func:`check_pending` before
it imports the app, so a release too broken to build is still caught, and
:func:`mark_healthy` once the app is up. A boot that hangs past the timeout, or
a second boot of a release that never got healthy, goes back to the previous
commit.

The marker names where core is reset to, so it lives in the checkout's git
directory, behind the same wall as the code: whoever can write it can already
rewrite core. It is never read from the instance, which chief writes freely.
"""

import contextlib
import fcntl
import json
import logging
import os
import re
import sqlite3
import threading
import time
from collections.abc import Callable, Iterator
from dataclasses import asdict, dataclass, replace
from pathlib import Path
from typing import TextIO

from chief.install import checkout
from chief.persistence.private_files import forget_take_over, hand_back
from chief.persistence.state_dir import (
    copy_database,
    database_file,
    state_dir,
    upgrade_copy,
)
from chief.private_file import write_private
from chief.restart.notice import take_restart_notice, write_restart_notice

logger = logging.getLogger(__name__)

#: The marker's name within the checkout's git directory.
MARKER_NAME = "chief-update-pending.json"

#: A release holding this file keeps its in-flight record in the state dir.
STATE_DIR_MODULE = "src/chief/persistence/state_dir.py"
#: A release holding this one keeps chief's other files there too.
PRIVATE_FILES_MODULE = "src/chief/persistence/private_files.py"
#: Beside the marker, walled like it: a revert went to a release without that.
_OLD_LAYOUT_NAME = "chief-old-layout-ran"
#: Beside the marker too: the last release this box reverted, and why.
_REVERTED_NAME = "chief-reverted-release.json"

# Below the restart notice's TTL, so the notice outlives the revert and can say
# what happened.
HEALTH_TIMEOUT_SECONDS = 180.0
#: Longer than an update can take: two syncs, of ten minutes at most.
SWITCH_SECONDS = 1500.0
#: Long enough for one that only looks before it refuses.
_LOOK_SECONDS = 5.0

_COMMIT = re.compile(r"[0-9a-f]{40}")

_timer: threading.Timer | None = None


@dataclass(frozen=True)
class PendingUpdate:
    """A switch to a new release that no boot has proven yet.

    Attributes:
        previous: Commit to revert to.
        previous_label: Its release tag, or a short hash.
        target: Release tag switched to.
        target_commit: The commit that tag names.
        boots: Boots of the target that have started.
        reason: Why the last of those ended, when it could say.
        upgrading: Whether a boot of the target went on to run database upgrade
            steps, so going back puts the database's copy back.
    """

    previous: str
    previous_label: str
    target: str
    target_commit: str
    boots: int = 0
    reason: str = ""
    upgrading: bool = False

    def __post_init__(self) -> None:
        """Refuse a field of the wrong shape.

        These values steer a boot and name where core is reset to, so a damaged
        marker must be dropped, never acted on or allowed to crash a boot.

        Raises:
            ValueError: A field has the wrong type, or a commit is not a full hash.
        """
        commits = (self.previous, self.target_commit)
        if not (
            all(isinstance(c, str) and _COMMIT.fullmatch(c) for c in commits)
            and isinstance(self.previous_label, str)
            and isinstance(self.target, str)
            and isinstance(self.reason, str)
            and type(self.boots) is int
            and type(self.upgrading) is bool
        ):
            raise ValueError("malformed update marker field")


def marker_path(repo_dir: Path) -> Path:
    """Locate the pending-update marker.

    Args:
        repo_dir: The box's git checkout.

    Returns:
        The marker file's path.

    Raises:
        checkout.GitError: Git failed.
    """
    return checkout.git_path(repo_dir, MARKER_NAME)


def read_pending(path: Path) -> PendingUpdate | None:
    """Read the marker.

    Args:
        path: The marker file.

    Returns:
        The pending update, or ``None`` when there is none. A corrupt or
        malformed marker is removed, so it can never block a boot.
    """
    try:
        return PendingUpdate(**json.loads(path.read_text()))
    except FileNotFoundError:
        return None
    except Exception:
        # Dropped, not raised, whatever is wrong with it.
        logger.exception("unreadable update marker at %s", path)
        with contextlib.suppress(OSError):
            path.unlink()
        return None


def write_pending(path: Path, pending: PendingUpdate) -> None:
    """Write the marker.

    Args:
        path: The marker file.
        pending: The switch on trial.
    """
    # Whole at every moment: another process may read it, and drops half a one.
    write_private(path, json.dumps(asdict(pending)).encode(), 0o600)


@contextlib.contextmanager
def update_lock(marker: Path, wait: float) -> Iterator[bool]:
    """Have the checkout and its marker to oneself: for a switch, or the way back.

    The OS frees it when its holder dies.

    Args:
        marker: The marker file; the lock lies beside it.
        wait: Seconds to wait for another holder.

    Yields:
        Whether it is ours.
    """
    try:
        # Closed to other accounts: whoever can open it can hold it.
        flags = os.O_RDWR | os.O_APPEND | os.O_CREAT
        handle = os.fdopen(os.open(_lock_file(marker), flags, 0o600), "a")
    except OSError:
        # No update can write here either, and this must never stop a boot.
        logger.exception("cannot open the update lock beside %s", marker)
        yield True
        return
    with handle:
        end = time.monotonic() + wait
        while not (ours := _try_lock(handle)) and time.monotonic() < end:
            time.sleep(0.1)
        yield ours


def update_lock_file(repo_dir: Path) -> Path | None:
    """Locate the lock's file, for a wall: whoever can open it can hold it.

    Args:
        repo_dir: The box's git checkout.

    Returns:
        The file, which the first boot makes; None when git can't say.
    """
    marker = _find_marker(repo_dir)
    return None if marker is None else _lock_file(marker)


def _lock_file(marker: Path) -> Path:
    return marker.with_suffix(".lock")


def _try_lock(handle: TextIO) -> bool:
    try:
        fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        return False
    return True


def switching(repo_dir: Path) -> bool:
    """Report whether an update is moving the checkout right now.

    Args:
        repo_dir: The box's git checkout.
    """
    marker = _find_marker(repo_dir)
    if marker is None:
        return False
    with update_lock(marker, 0) as free:
        return not free


def check_pending(
    instance_dir: Path,
    repo_dir: Path,
    *,
    sync: Callable[[Path], str | None],
    restart: Callable[[], None],
    timeout: float = HEALTH_TIMEOUT_SECONDS,
) -> None:
    """Put this boot of a new release on trial, or back out one that failed.

    A boot during an update waits for its end, then starts again on the new code.

    Args:
        instance_dir: The instance, holding the restart notice.
        repo_dir: The box's git checkout.
        sync: Installs the dependencies; returns an error message or ``None``.
        restart: Replaces this process, after a revert or an update.
        timeout: Seconds this boot has to call :func:`mark_healthy`.
    """
    path = _find_marker(repo_dir)
    if path is None:
        return
    with update_lock(path, 0) as free:
        if free:
            _start_trial(path, instance_dir, repo_dir, sync, restart, timeout)
            return
    logger.info("an update is under way: chief starts once it is over")
    with update_lock(path, SWITCH_SECONDS) as over:
        pass
    if over:
        restart()
    else:
        logger.error("the update does not end; starting without waiting for it")


def _start_trial(
    path: Path,
    instance_dir: Path,
    repo_dir: Path,
    sync: Callable[[Path], str | None],
    restart: Callable[[], None],
    timeout: float,
) -> None:
    """Act on the marker, if there is one; nothing else touches it meanwhile."""
    global _timer
    pending = read_pending(path)
    if pending is None:
        return
    try:
        head = checkout.head(repo_dir)
    except checkout.GitError:
        logger.exception("cannot check the pending update to %s", pending.target)
        return
    if head != pending.target_commit:
        if pending.upgrading and head == pending.previous:
            # A revert died between moving the checkout and the database.
            db_path = _configured_db(instance_dir)
            failed = _put_database_back(instance_dir, db_path, pending)
            _add_to_notice(
                state_dir(instance_dir / db_path),
                f"reverted from {pending.target}{failed}",
            )
        logger.warning(
            "checkout is no longer on %s; dropping its update marker", pending.target
        )
        path.unlink()
        return
    # Every switch is a fast-forward, so anything else was not written by one.
    if pending.previous == pending.target_commit or not checkout.is_ancestor(
        repo_dir, pending.previous, pending.target_commit
    ):
        logger.warning(
            "update marker for %s does not revert to an earlier commit; dropping it",
            pending.target,
        )
        path.unlink()
        return
    if pending.boots >= 1:
        if _revert(instance_dir, repo_dir, pending, sync):
            restart()
        return
    write_pending(path, replace(pending, boots=pending.boots + 1))
    # A thread, not a task: a hung boot may never yield the event loop.
    _timer = threading.Timer(
        timeout, _on_timeout, (instance_dir, repo_dir, sync, restart)
    )
    _timer.daemon = True
    _timer.start()


def on_trial() -> bool:
    """Report whether this boot reverts the release it runs if it fails."""
    return _timer is not None and _timer.is_alive()


def note_failure(repo_dir: Path, reason: str) -> None:
    """Keep why this boot of a release on trial is ending, for whoever is told.

    Args:
        repo_dir: The box's git checkout, holding the marker.
        reason: What went wrong.
    """
    path = _find_marker(repo_dir) if on_trial() else None
    pending = read_pending(path) if path is not None else None
    if path is not None and pending is not None:
        write_pending(path, replace(pending, reason=reason))


def note_upgrading(repo_dir: Path) -> None:
    """Record that this boot of a release on trial is about to change the database.

    Args:
        repo_dir: The box's git checkout, holding the marker.

    Raises:
        RuntimeError: The way back is already under way.
        checkout.GitError: Git failed.
        OSError: The marker could not be written.
    """
    if not on_trial():
        return
    path = marker_path(repo_dir)
    # A revert holds the lock from before it reads the marker until the restart.
    with update_lock(path, _LOOK_SECONDS) as free:
        if not free:
            raise RuntimeError(
                "chief is going back to the previous release, so no upgrade step "
                "was run"
            )
        pending = read_pending(path)
        if pending is not None:
            write_pending(path, replace(pending, upgrading=True))


def reverted_reason(repo_dir: Path, commit: str) -> str | None:
    """Say why this box went back from a release.

    Args:
        repo_dir: The box's git checkout.
        commit: The release's commit.

    Returns:
        What went wrong, or ``None`` when that release was not the last one reverted.
    """
    try:
        note = json.loads(checkout.git_path(repo_dir, _REVERTED_NAME).read_text())
        return str(note["reason"]) if note["commit"] == commit else None
    except (checkout.GitError, OSError, ValueError, KeyError, TypeError):
        return None


def _note_reverted(repo_dir: Path, commit: str, reason: str) -> None:
    """Leave what :func:`reverted_reason` reads. Never raises."""
    try:
        path = checkout.git_path(repo_dir, _REVERTED_NAME)
        path.write_text(json.dumps({"commit": commit, "reason": reason}))
    except (checkout.GitError, OSError):
        logger.exception("could not note the revert of %s", commit)


def mark_healthy(instance_dir: Path, repo_dir: Path) -> None:
    """Accept the running release: stop the clock and drop the marker.

    Args:
        instance_dir: The instance that came up.
        repo_dir: The box's git checkout, holding the marker.
    """
    if _timer is not None:
        _timer.cancel()
    path = _find_marker(repo_dir)
    if path is None:
        return
    pending = read_pending(path)
    # Without a boot it is a later update's, made since this process started.
    if pending is not None and pending.boots:
        path.unlink()
        logger.info("update to %s is healthy", pending.target)


def old_layout_note(repo_dir: Path) -> Path | None:
    """Find the note that a revert put an older data layout back in use.

    Args:
        repo_dir: The box's git checkout.

    Returns:
        The note, for the caller to delete once it has taken in what that
        release saved; None when there is none.
    """
    try:
        note = checkout.git_path(repo_dir, _OLD_LAYOUT_NAME)
    except (checkout.GitError, OSError):
        logger.exception("cannot look for a revert note in %s", repo_dir)
        return None
    return note if note.exists() else None


def _note_old_layout(repo_dir: Path, commit: str) -> None:
    """Leave the note if ``commit`` predates the state dir. Never raises."""
    # Not for a newer one: it ignores the old paths, so what is there is planted.
    try:
        if _predates(repo_dir, commit, STATE_DIR_MODULE):
            checkout.git_path(repo_dir, _OLD_LAYOUT_NAME).touch()
    except (checkout.GitError, OSError):
        logger.exception("could not note the revert to %s", commit)


def _predates(repo_dir: Path, commit: str, module: str) -> bool:
    """Tell whether ``commit`` is from before ``module``; False when git can't say."""
    try:
        return not checkout.has_file(repo_dir, commit, module)
    except (checkout.GitError, OSError):
        logger.exception("cannot look for %s in %s", module, commit)
        return False


def _configured_db(instance_dir: Path) -> Path:
    """Return ``config.db_path``, or its default when the config can't be read."""
    try:
        # Imported here: little loads before a boot can be reverted.
        from chief.config import load_config

        return load_config(instance_dir / "config.yaml").db_path
    except Exception:  # this release is failing, and a revert must go on
        logger.exception("cannot read db_path; taking the usual one")
        return Path("data/chief.db")


def _give_files(instance_dir: Path, db_path: Path, *, keep: bool) -> None:
    """Hand chief's files back to an older release; never stops a revert."""
    try:
        hand_back(db_path, instance_dir, keep=keep)
    except Exception:
        logger.exception("could not hand chief's files back in %s", instance_dir)


def _put_database_back(
    instance_dir: Path, db_path: Path, pending: PendingUpdate
) -> str:
    """Restore the copy saved before the upgrade; never stops a revert.

    Returns:
        What to add to the notice: empty unless it failed.
    """
    database = database_file(instance_dir / db_path)
    copy = upgrade_copy(database)
    try:
        copy_database(copy, database)
    except (OSError, sqlite3.Error) as exc:
        logger.exception("the database could not be put back from %s", copy)
        return (
            f", but the database could not be put back ({exc}): it stays as "
            f"{pending.target} left it, and the copy from before is {copy}"
        )
    logger.info("put the database back as it was before %s", pending.target)
    return ""


def _add_to_notice(folder: Path, outcome: str) -> None:
    """Have the pending restart notice say ``outcome``; never stops a revert."""
    try:
        notice = take_restart_notice(folder)
        if notice is not None:
            reason = f"{notice.reason} — {outcome}" if notice.reason else outcome
            write_restart_notice(folder, replace(notice, reason=reason))
    except Exception:
        logger.exception("could not add to the restart notice in %s", folder)


def _find_marker(repo_dir: Path) -> Path | None:
    """Locate the marker for a boot, which a failing git must never stop."""
    try:
        return marker_path(repo_dir)
    except (checkout.GitError, OSError):
        logger.exception("cannot look for a pending update in %s", repo_dir)
        return None


def _on_timeout(
    instance_dir: Path,
    repo_dir: Path,
    sync: Callable[[Path], str | None],
    restart: Callable[[], None],
) -> None:
    """Revert a boot that did not get healthy in time."""
    path = _find_marker(repo_dir)
    if path is None:
        return
    # An update that finds this release on trial refuses, so it is soon ours.
    with update_lock(path, _LOOK_SECONDS):
        pending = read_pending(path)
        if pending is not None and _revert(instance_dir, repo_dir, pending, sync):
            restart()


def _revert(
    instance_dir: Path,
    repo_dir: Path,
    pending: PendingUpdate,
    sync: Callable[[Path], str | None],
) -> bool:
    """Return to the previous commit; False leaves this release running."""
    path = marker_path(repo_dir)
    # All of this before the reset, while this release's code is still in place.
    db_path = _configured_db(instance_dir)
    older = _predates(repo_dir, pending.previous, PRIVATE_FILES_MODULE)
    if older:
        # A copy: a boot that is only slow goes on reading its own while this syncs.
        _give_files(instance_dir, db_path, keep=True)
    stuck = checkout.reset_to(repo_dir, pending.previous)
    if stuck is not None:
        logger.error(
            "%s failed its health check and could not be reverted to %s: %s",
            pending.target,
            pending.previous_label,
            stuck,
        )
        path.unlink(missing_ok=True)
        return False
    first = ""
    if pending.upgrading:
        # Before anything slow: chief may die in the sync, and a release without
        # this code would then run on the upgraded database.
        first = _put_database_back(instance_dir, db_path, pending)
    if older:
        # Now, not after the sync: chief may die there, and the older release runs.
        forget_take_over(db_path, instance_dir)
    _note_old_layout(repo_dir, pending.previous)
    why = pending.reason or "it did not come up"
    _note_reverted(repo_dir, pending.target_commit, why)
    failure = sync(repo_dir)
    outcome = (
        f"{pending.target} failed its health check ({why}); reverted to "
        f"{pending.previous_label}"
    )
    if failure is not None:
        outcome += (
            f", but could not sync its dependencies ({failure}); "
            f"run `uv sync --frozen` in {repo_dir}, then restart"
        )
    logger.error(outcome)
    if older:
        # Now for good, with what a hung boot saved while this synced.
        _give_files(instance_dir, db_path, keep=False)
    if pending.upgrading:
        # Again, as late as can be: a hung boot may have written since.
        again = _put_database_back(instance_dir, db_path, pending)
        # If the first one worked, the database is back whatever this one did.
        if first:
            outcome += again
    # Where the previous release looks for the notice.
    folder = instance_dir / "data" if older else state_dir(instance_dir / db_path)
    _add_to_notice(folder, outcome)
    path.unlink(missing_ok=True)
    return True
