"""The pending-update marker: a release is on trial until a boot proves it."""

import json
import logging
from dataclasses import asdict, dataclass
from pathlib import Path

logger = logging.getLogger(__name__)

#: Relative to the instance dir.
PENDING_PATH = Path("data") / "update_pending.json"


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


def read_pending(path: Path) -> PendingUpdate | None:
    """Read the marker.

    Args:
        path: The marker file.

    Returns:
        The pending update, or ``None`` when there is none. A corrupt marker is
        removed, so it can never block a boot.
    """
    try:
        return PendingUpdate(**json.loads(path.read_text()))
    except FileNotFoundError:
        return None
    except (ValueError, TypeError):
        logger.exception("unreadable update marker at %s", path)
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
