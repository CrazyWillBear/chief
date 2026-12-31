"""Each squad's shared folder, which its sessions write with no card."""

import logging
import re
from pathlib import Path

from chief.gate_rules import FILE_TOOLS
from chief.home import chief_home
from chief.hooks.context import SquadSeat
from chief.provider.base import ToolCall
from chief.tools.nofollow import real_path

_SHARED_DIR = Path("data/squads")
logger = logging.getLogger(__name__)


def folder_name(squad_key: str) -> str:
    """Make a squad's folder name: each run of other characters becomes one ``-``."""
    return re.sub(r"[^0-9A-Za-z]+", "-", squad_key)


def shared_dir(squad_key: str) -> Path:
    """Locate a squad's shared folder, which outlives a rename and the squad.

    Args:
        squad_key: The squad's ``Squad.key``.
    """
    return chief_home() / _SHARED_DIR / folder_name(squad_key)


def make_shared_dir(squad_key: str) -> None:
    """Make a squad's shared folder; a failure only logs.

    Args:
        squad_key: The squad's ``Squad.key``.
    """
    folder = shared_dir(squad_key)
    try:
        folder.mkdir(parents=True, exist_ok=True)
    except OSError:  # a write there makes it too, or shows the agent why not
        logger.exception("could not make squad folder %s", folder)


def own_shared_dir(seat: SquadSeat) -> Path:
    """Locate a seat's shared folder without following a link in its place.

    The shell can swap the folder for a symlink, and following that would open
    wherever it points.

    Args:
        seat: The thread's squad.
    """
    return real_path(chief_home()) / _SHARED_DIR / folder_name(seat.key)


def in_shared_folder(seat: SquadSeat | None, call: ToolCall) -> bool:
    """Tell whether a call writes a file in the caller's own squad's folder.

    Args:
        seat: The calling thread's squad, if it is in one.
        call: The call as the gate pinned it (``CoreRules.pin``), so its path is
            absolute and already resolved.
    """
    path = call.arguments.get("path")
    if seat is None or call.name not in FILE_TOOLS or not isinstance(path, str):
        return False
    target = Path(path)
    return ".." not in target.parts and target.is_relative_to(own_shared_dir(seat))
