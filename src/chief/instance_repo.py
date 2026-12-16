"""What the instance's history leaves alone, and the checks on its ``.git``."""

import fnmatch
import logging
import os
from collections.abc import Sequence
from pathlib import Path

logger = logging.getLogger(__name__)

#: Read positions that only move forward: restoring one replays what was handled.
NEVER_RESTORED = ("imessage_cursor*",)
#: Private, noisy or rebuildable instance files that history never holds.
IGNORED = (
    "secrets/",
    "*.db",
    "*.db-*",
    "*.sqlite*",
    "*.sock",
    "*.log",
    "data/chief.lock",
    "data/audit.jsonl",
    "__pycache__/",
    ".venv/",
    ".cache/",
    "*_cache/",
    "node_modules/",
    *NEVER_RESTORED,
)

GC_TIMEOUT = 300.0
#: Git's own ``gc.auto`` default, which the isolated git otherwise zeroes.
GC_AUTO = 6700
#: The isolated git never auto-gcs. Foreground, so none outlives the history lock.
GC_ARGS = (
    "-c",
    "gc.autoDetach=false",
    "-c",
    f"gc.auto={GC_AUTO}",
    "gc",
    "--auto",
    "--quiet",
)


def never_restored(path: str) -> bool:
    """Whether ``path`` names a :data:`NEVER_RESTORED` file, which rollback skips."""
    return any(fnmatch.fnmatchcase(Path(path).name, p) for p in NEVER_RESTORED)


def untrusted(git_dir: Path) -> str | None:
    """Say why ``git_dir`` may not be the instance's own repo, if it may not be.

    Args:
        git_dir: The instance's ``.git``.

    Returns:
        The reason, or None: a ``.git`` file, a symlink anywhere in it, or a
        hard link outside ``objects/`` (each can lead where the shell writes,
        or give it a second name for a file the daemon trusts).
    """
    if git_dir.is_symlink():
        return ".git is a symlink"
    if not git_dir.exists():
        return None
    if not git_dir.is_dir():
        return ".git is a file, not the instance's own repo"
    for folder, dirs, files in os.walk(git_dir):
        for name in (*dirs, *files):
            path = Path(folder, name)
            shown = path.relative_to(git_dir.parent)
            if path.is_symlink():
                return f"{shown} is a symlink"
            # A local clone hard-links its objects; they're content-addressed.
            if name in files and shown.parts[1] != "objects":
                if path.lstat().st_nlink > 1:
                    return f"{shown} is hard-linked"
    return None


def clear_locks(git_dir: Path) -> None:
    """Remove every ``*.lock`` under ``git_dir`` a killed git left behind.

    Only safe while no other git runs there: the single-instance lock and
    the history's own lock make the daemon the only writer. Never raises.

    Args:
        git_dir: The instance's ``.git`` (a real directory).
    """
    for folder, _, files in os.walk(git_dir):
        for name in files:
            if name.endswith(".lock"):
                path = Path(folder) / name
                logger.warning("removing leftover git lock %s", path)
                try:
                    path.unlink(missing_ok=True)
                except OSError:
                    logger.exception("could not remove %s", path)


def write_excludes(git_dir: Path) -> None:
    """Add any :data:`IGNORED` pattern missing from ``info/exclude``.

    Untracked, so no turn or rollback can change it.

    Args:
        git_dir: The instance's ``.git``.

    Raises:
        OSError: The file could not be read or written.
    """
    exclude = git_dir / "info" / "exclude"
    exclude.parent.mkdir(exist_ok=True)
    text = exclude.read_text() if exclude.exists() else ""
    missing = [line for line in IGNORED if line not in text.splitlines()]
    if missing:
        gap = "\n" if text and not text.endswith("\n") else ""
        exclude.write_text(text + gap + "\n".join(missing) + "\n")


def wall_paths(root: Path, walls: Sequence[Path]) -> list[str]:
    """Each wall as an instance-relative path, case-folded.

    Args:
        root: The instance.
        walls: What the shell may not change.

    Returns:
        Each wall as written (the path git sees, even through a symlink) and
        resolved, for those inside the instance.
    """
    top, real_top = Path(os.path.abspath(root)), root.resolve()
    found: list[str] = []
    for wall in walls:
        for path, base in (
            (Path(os.path.abspath(wall)), top),
            (wall.resolve(), real_top),
        ):
            if path.is_relative_to(base) and path != base:
                # Folded, since a case-insensitive disk takes any case of a name.
                relative = str(path.relative_to(base)).casefold()
                found += [] if relative in found else [relative]
    return found
