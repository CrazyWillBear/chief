"""Names, finds and clears the folder each thread has under ``data/sessions/``.

The thread key is percent-encoded into the folder's name, so no key can name a path
outside the root; capitals are escaped as well, so keys that differ only by case stay
distinct on a case-insensitive disk. The sweep unlinks a symlinked folder rather than
delete through it. What is in a folder is :mod:`chief.persistence.session_files`'s.
"""

import logging
import re
import shutil
import urllib.parse
from collections.abc import Callable, Collection
from pathlib import Path

logger = logging.getLogger(__name__)

SESSIONS_DIR = Path("data/sessions")
# A percent escape (always upper-case hex) or a bare ASCII capital.
_ESCAPE_OR_CAPITAL = re.compile(r"%[0-9A-F]{2}|[A-Z]")
# The longest file name common disks allow, in bytes.
_MAX_FOLDER_NAME = 255


def _dir_name(thread_key: str) -> str:
    """Encode a key so names differ even on a case-insensitive filesystem.

    Percent-encoding leaves letters alone, so ``web:Foo`` and ``web:foo`` would
    share a folder on macOS's default disk. Capitals are escaped too (``%46``);
    escapes stay upper-case hex and every literal letter is lower-case, so two
    distinct keys never collide when case is ignored.
    """
    quoted = urllib.parse.quote(thread_key, safe="")
    return _ESCAPE_OR_CAPITAL.sub(
        lambda m: m.group() if m.group().startswith("%") else f"%{ord(m.group()):02X}",
        quoted,
    )


def session_dir(thread_key: str, root: Path | None = None) -> Path:
    """Return the directory holding a thread's files.

    Args:
        thread_key: The thread's key; percent-encoded (capitals too) into one
            path segment.
        root: Parent directory; defaults to ``SESSIONS_DIR`` read at call time.

    Returns:
        The thread's directory (not created). A symlink there is returned as it
        is; callers never read or write through it.

    Raises:
        ValueError: The key encodes to an empty name, which is the root itself.
    """
    root = SESSIONS_DIR if root is None else root
    name = _dir_name(thread_key)
    if name.startswith("."):
        name = "%2E" + name[1:]
    if not name:
        raise ValueError(f"thread key {thread_key!r} escapes {root}")
    return root / name


def tidy_key(thread_key: str) -> str:
    """Trim a new thread's key and collapse its runs of whitespace.

    A key already stored is used as it is, spaces and all.

    Args:
        thread_key: The key as asked for.

    Returns:
        The key to store; empty when it was blank.
    """
    return " ".join(thread_key.split())


def nameable(thread_key: str) -> bool:
    """Tell whether a thread's folder name fits on disk, so its turns can run.

    Args:
        thread_key: The thread's key.
    """
    return len(session_dir(thread_key).name) <= _MAX_FOLDER_NAME


def session_keys(root: Path | None = None, *, linked: bool = False) -> list[str]:
    """List the chats that have a folder of their own, a finished one's too.

    Args:
        root: Sessions directory; defaults to ``SESSIONS_DIR`` read at call time.
        linked: Also name a folder that is a symlink, which is never followed.
    """
    root = SESSIONS_DIR if root is None else root
    if root.is_symlink() or not root.is_dir():
        return []
    return [
        urllib.parse.unquote(entry.name)
        for entry in sorted(root.iterdir())
        if (linked if entry.is_symlink() else entry.is_dir())
    ]


def sweep_dirs(root: Path, keep: Callable[[str], bool]) -> list[Path]:
    """Remove each directory or link in ``root`` whose name ``keep`` rejects.

    A symlink is unlinked, never followed. Nothing is done when ``root`` is
    itself a symlink or is missing.

    Args:
        root: The directory whose entries are checked.
        keep: Called with each entry's name; False removes the entry.

    Returns:
        The entries removed, in name order.
    """
    if root.is_symlink() or not root.is_dir():
        return []
    removed: list[Path] = []
    for entry in sorted(root.iterdir()):
        # is_symlink before is_dir: is_dir follows a link out of the tree.
        linked = entry.is_symlink()
        if not linked and not entry.is_dir():
            continue
        if keep(entry.name):
            continue
        try:
            # An orphaned link is unlinked, never followed.
            entry.unlink() if linked else shutil.rmtree(entry)
        except OSError:
            # Left for the next boot's sweep to retry.
            logger.warning("could not remove orphan dir %s", entry, exc_info=True)
            continue
        removed.append(entry)
        logger.info("removed orphan dir %s", entry)
    return removed


def sweep_orphans(live: Collection[str], root: Path | None = None) -> list[Path]:
    """Remove thread directories whose key has no session row.

    Args:
        live: Keys of the threads that still have a session row.
        root: Sessions directory; defaults to ``SESSIONS_DIR`` read at call time.

    Returns:
        The directories removed, in name order.
    """
    root = SESSIONS_DIR if root is None else root
    return sweep_dirs(root, lambda name: urllib.parse.unquote(name) in live)
