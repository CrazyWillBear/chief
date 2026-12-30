"""Each squad's Instructions.md: read by its leader and members, owner-only.

It sits in ``squads/<folder>`` under the instance, beside the squad's shared
folder (``data/squads/<folder>``) rather than in it, so members, who write the
shared folder with no card, cannot reach it. The folder is walled from the shell
and floored for the file tools (``boot/walls.py``).
"""

from pathlib import Path

from chief.home import chief_home
from chief.persistence.session_files import INSTRUCTIONS_FILE
from chief.squads.shared import folder_name

SQUADS_DIR = Path("squads")


def squad_instructions_file(squad_key: str) -> Path:
    """Locate a squad's Instructions.md; it may not exist.

    Args:
        squad_key: The squad's ``Squad.key``.
    """
    return chief_home() / SQUADS_DIR / folder_name(squad_key) / INSTRUCTIONS_FILE
