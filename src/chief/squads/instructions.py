"""Each squad's Instructions.md: read by its leader and members, owner-only.

It sits in ``squads/<folder>`` under the instance, beside the squad's shared
folder (``data/squads/<folder>``) rather than in it, so members, who write the
shared folder with no card, cannot reach it. The folder is walled from the shell
and floored for the file tools (``boot/walls.py``). It goes with its squad: every
change to the squads removes the folder of any squad that is gone.
"""

from collections.abc import Iterable
from pathlib import Path

from chief.home import chief_home
from chief.persistence.session_dirs import sweep_dirs
from chief.persistence.session_files import INSTRUCTIONS_FILE, read_instructions
from chief.private_file import write_private
from chief.squads.shared import folder_name

SQUADS_DIR = Path("squads")


def squad_instructions_file(squad_key: str) -> Path:
    """Locate a squad's Instructions.md; it may not exist.

    Args:
        squad_key: The squad's ``Squad.key``.
    """
    return chief_home() / SQUADS_DIR / folder_name(squad_key) / INSTRUCTIONS_FILE


def has_instructions(squad_key: str) -> bool:
    """Tell whether a squad's Instructions.md holds any text its sessions get.

    Args:
        squad_key: The squad's ``Squad.key``.
    """
    text, _ = read_instructions(squad_instructions_file(squad_key))
    return bool(text)


def save_instructions(squad_key: str, text: str) -> None:
    """Replace a squad's Instructions.md, never writing through a link.

    Args:
        squad_key: The squad's ``Squad.key``.
        text: The new text, stripped; empty clears it.

    Raises:
        OSError: If its folder is a symlink, or the file cannot be written.
    """
    path = squad_instructions_file(squad_key)
    if path.parent.is_symlink():
        raise OSError(f"{path.parent} is a symlink, which is never written through")
    path.parent.mkdir(parents=True, exist_ok=True)
    data = f"{text}\n" if text else ""
    write_private(path, data.encode(), 0o600, follow_link=False)


def sweep_instructions(squad_keys: Iterable[str]) -> list[Path]:
    """Remove each folder under ``squads/`` whose squad is not in ``squad_keys``.

    A symlinked folder is unlinked, never followed.

    Args:
        squad_keys: The key of every squad that still exists.

    Returns:
        The folders removed.
    """
    live = {folder_name(key) for key in squad_keys}
    return sweep_dirs(chief_home() / SQUADS_DIR, lambda name: name in live)
