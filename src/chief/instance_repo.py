"""The instance's ``.git``: what vets it and keeps it in order around git."""

import logging
import os
import shutil
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager
from pathlib import Path
from subprocess import CompletedProcess

from chief.tools.nofollow import open_resolved, real_path
from chief.tools.shell.sandbox import RESTORE_DIR

logger = logging.getLogger(__name__)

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
)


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


def exclude_ignored(git_dir: Path) -> None:
    """List every :data:`IGNORED` pattern in the repo's own exclude file.

    Args:
        git_dir: The instance's ``.git``.

    Raises:
        OSError: The file could not be read or written.
    """
    # Untracked, so no turn or rollback can change it.
    exclude = git_dir / "info" / "exclude"
    exclude.parent.mkdir(exist_ok=True)
    text = exclude.read_text() if exclude.exists() else ""
    missing = [line for line in IGNORED if line not in text.splitlines()]
    if missing:
        gap = "\n" if text and not text.endswith("\n") else ""
        exclude.write_text(text + gap + "\n".join(missing) + "\n")


def unstage_unsafe(git: Callable[..., "CompletedProcess[str] | None"]) -> None:
    """Drop from the index what history must never hold.

    Args:
        git: Runs one git command in the instance; None when it could not.
    """
    # A .gitignore negation outranks info/exclude; command-line patterns don't.
    excludes = (f"--exclude={pattern}" for pattern in IGNORED)
    found = git("ls-files", "-z", "--cached", "--ignored", *excludes)
    paths = [p for p in found.stdout.split("\0") if p] if found else []
    # A nested repo is a gitlink; once tracked, git checks its status, which
    # runs that repo's own (shell-written) config.
    staged = git("ls-files", "-z", "--stage")
    for entry in staged.stdout.split("\0") if staged else ():
        mode, _, name = entry.partition("\t")
        if mode.startswith("160000 "):
            paths.append(name)
    if paths:
        git("--literal-pathspecs", "rm", "--cached", "-f", "-q", "--", *paths)


def publish_index(git_dir: Path, index: Path) -> None:
    """Show the daemon's index to the shell's own ``git status``. Never raises.

    Args:
        git_dir: The instance's ``.git``.
        index: The daemon's index, inside it.
    """
    # The shell's git reads .git/index; the daemon never does.
    copy = index.with_name(f"{index.name}.copy")
    try:
        _copy_index(index, copy)
        os.replace(copy, git_dir / "index")
    except OSError:
        logger.warning("could not copy the index for the shell's git status")


def _copy_index(source: Path, target: Path) -> None:
    """Copy an index inside ``.git``, following no link at either end.

    Args:
        source: The index to copy.
        target: Replaced by a new file; a link there is removed, not followed.

    Raises:
        OSError: ``source`` is missing or a link, or ``target`` can't be made.
    """
    source, target = (real_path(p.parent) / p.name for p in (source, target))
    target.unlink(missing_ok=True)
    create = os.O_WRONLY | os.O_CREAT | os.O_EXCL
    with (
        os.fdopen(open_resolved(source, os.O_RDONLY), "rb") as read,
        os.fdopen(open_resolved(target, create), "wb") as write,
    ):
        shutil.copyfileobj(read, write)
        write.flush()
        # Git trusts a file's stat unless it is as new as the index, so keep the age.
        stat = os.fstat(read.fileno())
        os.utime(write.fileno(), ns=(stat.st_atime_ns, stat.st_mtime_ns))


def drop_restore_index(git_dir: Path) -> None:
    """Delete what a restore left in its directory, following no link.

    Args:
        git_dir: The instance's ``.git``; nothing happens if it is a link.
    """
    if not git_dir.is_symlink():
        shutil.rmtree(git_dir / RESTORE_DIR, ignore_errors=True)


@contextmanager
def restore_index(git_dir: Path, index: Path) -> Iterator[Path]:
    """A throwaway copy of ``index`` for one restore, gone on exit.

    A restore can be raced into writing anything beside its index, so nothing
    in that directory is read again.

    Args:
        git_dir: The instance's ``.git``.
        index: The index to start from.

    Yields:
        The copy.

    Raises:
        OSError: The copy could not be made.
    """
    drop_restore_index(git_dir)
    try:
        (git_dir / RESTORE_DIR).mkdir()
        copy = git_dir / RESTORE_DIR / "index"
        _copy_index(index, copy)
        yield copy
    finally:
        drop_restore_index(git_dir)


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
