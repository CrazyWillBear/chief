"""Chief's own small files, and the way to and from where older releases kept them.

What chief alone writes and reads back lives in its private folder
(:func:`~chief.persistence.state_dir.state_dir`). A boot brings in what an older
release kept outside it, once, and a revert to such a release hands it back.
"""

import logging
import os
import stat
from collections.abc import Iterator
from pathlib import Path

from chief.persistence.state_dir import copy_whole, state_dir

logger = logging.getLogger(__name__)

#: The iMessage read position; the adapter keeps more files beside it.
IMESSAGE_CURSOR = "imessage_cursor"
LEFT_BEHIND_TOLD = "left-behind-schedules-told"
MCP_OAUTH_NOTIFIED = "mcp-oauth-notified.json"
MCP_START_NOTIFIED = "mcp-start-notified.json"
MONITOR_SEEN = "monitor_seen.json"
RESTART_NOTICE = "restart_notice.json"
SANDBOX_STATUS = "shell-sandbox-status"
STALE_COPIES = "stale-copies.json"
SUBAGENT_NOTICES = "subagent_notices.json"
UPDATE_STATUS = "update_status.json"

#: Older releases kept these beside the database...
_BESIDE_DB = (
    *(IMESSAGE_CURSOR + end for end in ("", ".base", ".owner", ".owner.base")),
    LEFT_BEHIND_TOLD,
    MCP_OAUTH_NOTIFIED,
    MCP_START_NOTIFIED,
    MONITOR_SEEN,
    SANDBOX_STATUS,
    STALE_COPIES,
    SUBAGENT_NOTICES,
)
#: ...and these in the instance's ``data/``, wherever the database is.
_IN_DATA = (RESTART_NOTICE, UPDATE_STATUS)
#: There once the old files are in: what turns up at an old path later is not one.
_TAKEN = "taken-over"


def take_over(db_path: Path, root: Path = Path(".")) -> None:
    """Bring in an older release's files, once, and remove them where they were.

    Only a regular file is taken. Until this has run through, such a file is the
    live one and replaces whatever the private folder holds under its name. Run it
    before anything reads the files and before the first shell.

    Args:
        db_path: ``config.db_path``.
        root: The instance dir.

    Raises:
        OSError: A file could not be copied; the next call tries again.
    """
    folder = state_dir(root / db_path)
    marker = folder / _TAKEN
    if marker.exists():
        return
    folder.mkdir(parents=True, exist_ok=True)
    for old, new in _places(db_path, root):
        try:
            mode = old.lstat().st_mode
        except FileNotFoundError:
            continue
        if not stat.S_ISREG(mode):
            logger.warning("%s is not a file, so it is not taken in", old)
            continue
        copy_whole(old, new)
        try:
            old.unlink()
        except OSError:
            logger.warning("could not remove %s", old, exc_info=True)
    marker.touch()


def hand_back(db_path: Path, root: Path) -> None:
    """Move each file back to where a release without the private folder reads it.

    The next :func:`take_over` brings in what that release saves. Never raises for
    a file that can't be moved.

    Args:
        db_path: ``config.db_path``.
        root: The instance dir.
    """
    for old, new in _places(db_path, root):
        if not new.is_file():
            continue
        try:
            os.replace(new, old)
        except OSError:
            logger.exception("could not hand back %s", old)
    (state_dir(root / db_path) / _TAKEN).unlink(missing_ok=True)


def _places(db_path: Path, root: Path) -> Iterator[tuple[Path, Path]]:
    """Each file's old and new path."""
    db = root / db_path
    for names, folder in ((_BESIDE_DB, db.parent), (_IN_DATA, root / "data")):
        for name in names:
            yield folder / name, state_dir(db) / name
