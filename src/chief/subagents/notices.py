"""Restart notices for subagents (PRD #308).

They record who to tell, after the reboot, that their subagent died with the old
process.

A restart doesn't wait for subagents and they aren't resumable, so just before
the exec the pool's live runs are written here; the fresh daemon takes the file
once it serves and wakes each parent with its notice, so the parent can decide
whether to respawn. Stamped and dropped when old like the restart notice
(``chief.restart.notice``), so a file an exec never followed can't be claimed by
some later, unrelated boot.
"""

from pathlib import Path
from typing import Any

from chief.persistence.private_files import SUBAGENT_NOTICES
from chief.restart.notice import take_stamped, write_stamped


def write_notices(data_dir: Path, notices: list[dict[str, Any]]) -> None:
    """Write the notices file, stamped now; does nothing for an empty list.

    Args:
        data_dir: Directory holding the file; created if missing.
        notices: ``{parent_key, parent_channel, text}`` entries.
    """
    if not notices:
        return
    write_stamped(data_dir / SUBAGENT_NOTICES, {"notices": notices})


def take_notices(data_dir: Path) -> list[dict[str, str]]:
    """Read and consume the notices file, never raising.

    A corrupt file must not block a boot.

    Args:
        data_dir: Directory holding the file.

    Returns:
        The notices; empty when the file is absent, stale, or unreadable.
    """
    notices = take_stamped(
        data_dir / SUBAGENT_NOTICES,
        lambda data: [
            {k: str(n[k]) for k in ("parent_key", "parent_channel", "text")}
            for n in data.get("notices", [])
        ],
    )
    return notices or []
