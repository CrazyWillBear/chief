"""The pending-update marker: a release is on trial until a boot proves it.

``update`` leaves the marker. The entrypoint calls :func:`check_pending` before
it imports the app, so a release too broken to build is still caught, and
:func:`mark_healthy` once the app is up. A boot that hangs past the timeout, or
a second boot of a release that never got healthy, goes back to the previous
commit.
"""

import contextlib
import json
import logging
import re
import threading
from collections.abc import Callable
from dataclasses import asdict, dataclass, replace
from pathlib import Path

from chief.install import checkout
from chief.restart.notice import take_restart_notice, write_restart_notice

logger = logging.getLogger(__name__)

#: Relative to the instance dir.
PENDING_PATH = Path("data") / "update_pending.json"

# Below the restart notice's TTL, so the notice outlives the revert and can say
# what happened.
HEALTH_TIMEOUT_SECONDS = 180.0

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
    """

    previous: str
    previous_label: str
    target: str
    target_commit: str
    boots: int = 0

    def __post_init__(self) -> None:
        """Refuse a field of the wrong shape.

        The marker is a file in ``data/`` that anything may have written, and
        these values steer a boot and name where core is reset to.

        Raises:
            ValueError: A field has the wrong type, or a commit is not a full hash.
        """
        commits = (self.previous, self.target_commit)
        if not (
            all(isinstance(c, str) and _COMMIT.fullmatch(c) for c in commits)
            and isinstance(self.previous_label, str)
            and isinstance(self.target, str)
            and type(self.boots) is int
        ):
            raise ValueError("malformed update marker field")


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
        path: The marker file; its directory is created if missing.
        pending: The switch on trial.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(asdict(pending)))


def check_pending(
    instance_dir: Path,
    repo_dir: Path,
    *,
    sync: Callable[[Path], str | None],
    restart: Callable[[], None],
    timeout: float = HEALTH_TIMEOUT_SECONDS,
) -> None:
    """Put this boot of a new release on trial, or back out one that failed.

    Args:
        instance_dir: The instance, holding the marker.
        repo_dir: The box's git checkout.
        sync: Installs the dependencies; returns an error message or ``None``.
        restart: Replaces this process, after a revert.
        timeout: Seconds this boot has to call :func:`mark_healthy`.
    """
    global _timer
    path = instance_dir / PENDING_PATH
    pending = read_pending(path)
    if pending is None:
        return
    try:
        head = checkout.head(repo_dir)
    except checkout.GitError:
        logger.exception("cannot check the pending update to %s", pending.target)
        return
    if head != pending.target_commit:
        logger.warning(
            "checkout is no longer on %s; dropping its update marker", pending.target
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


def mark_healthy(instance_dir: Path) -> None:
    """Accept the running release: stop the clock and drop the marker.

    Args:
        instance_dir: The instance, holding the marker.
    """
    if _timer is not None:
        _timer.cancel()
    path = instance_dir / PENDING_PATH
    pending = read_pending(path)
    if pending is not None:
        path.unlink()
        logger.info("update to %s is healthy", pending.target)


def _on_timeout(
    instance_dir: Path,
    repo_dir: Path,
    sync: Callable[[Path], str | None],
    restart: Callable[[], None],
) -> None:
    """Revert a boot that did not get healthy in time."""
    pending = read_pending(instance_dir / PENDING_PATH)
    if pending is not None and _revert(instance_dir, repo_dir, pending, sync):
        restart()


def _revert(
    instance_dir: Path,
    repo_dir: Path,
    pending: PendingUpdate,
    sync: Callable[[Path], str | None],
) -> bool:
    """Return to the previous commit; False leaves this release running."""
    path = instance_dir / PENDING_PATH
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
    failure = sync(repo_dir)
    if failure is not None:
        logger.error("dependency sync after reverting failed: %s", failure)
    outcome = (
        f"{pending.target} failed its health check; reverted to "
        f"{pending.previous_label}"
    )
    logger.error(outcome)
    notice = take_restart_notice(instance_dir)
    if notice is not None:
        reason = f"{notice.reason} — {outcome}" if notice.reason else outcome
        write_restart_notice(instance_dir, replace(notice, reason=reason))
    path.unlink(missing_ok=True)
    return True
