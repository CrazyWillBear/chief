"""The persisted "always allow" set: the gate's one file on disk."""

import json
import logging
import stat
from pathlib import Path

from chief.private_file import write_private

logger = logging.getLogger(__name__)

#: The "always allow" file's name in the data dir.
APPROVED_NAME = "gate_approved.json"


def load_approved(path: Path) -> set[str]:
    """Read the persisted "always allow" tool names.

    Args:
        path: JSON file written by ``save_approved``.

    Returns:
        The tool names; empty when the file does not exist.
    """
    if not path.exists():
        return set()
    return set(json.loads(path.read_text()))


def save_approved(names: set[str], path: Path) -> None:
    """Persist the "always allow" tool names, sorted for a stable file.

    An existing file is rewritten and keeps its mode; a new one is private. A link,
    or anything else that is not a regular file, is logged and left as it is.

    Args:
        names: Tool names to store.
        path: JSON file to write; its directory is created if missing.

    Raises:
        OSError: If it could not be written.
    """
    try:
        info = path.lstat()
    except FileNotFoundError:
        mode = 0o600
    else:
        if not stat.S_ISREG(info.st_mode):
            logger.warning("%s is not a regular file; not writing it", path)
            return
        mode = stat.S_IMODE(info.st_mode)
    data = json.dumps(sorted(names)).encode()
    # In place: the shell's walls sit on the file itself.
    write_private(path, data, mode, follow_link=False, in_place=True)
