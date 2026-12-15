"""The persisted "always allow" set: the gate's one file on disk."""

import json
from pathlib import Path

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

    Args:
        names: Tool names to store.
        path: JSON file to write; its directory is created if missing.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(sorted(names)))
