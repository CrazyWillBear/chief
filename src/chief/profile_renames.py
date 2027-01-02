"""A profile's rename, kept until every chat on it has the new name.

config.yaml gets the new name first and each chat's file after, so a crash, or a
chat that can't be saved, would leave a chat naming a profile that is gone, which
runs it on the default. What is still to do is written down in the state folder
before the rename, and done again at the next start.
"""

import json
import logging
from pathlib import Path

from chief.agent.manager import SessionManager
from chief.persistence.state_dir import state_dir
from chief.private_file import write_private

logger = logging.getLogger(__name__)


def renames_file(db_path: Path) -> Path:
    """Where the renames still to finish are kept.

    Args:
        db_path: ``config.db_path``.
    """
    return state_dir(db_path) / "profile-renames.json"


def _pending(record: Path) -> dict[str, str]:
    """Each old name with the new one; a record that can't be read holds none."""
    try:
        held = json.loads(record.read_text())
        return {str(old): str(new) for old, new in held.items()}
    except FileNotFoundError:
        return {}
    except (OSError, ValueError, AttributeError):
        logger.exception("could not read %s", record)
        return {}


def _save(record: Path, pending: dict[str, str]) -> None:
    if not pending:
        record.unlink(missing_ok=True)
        return
    record.parent.mkdir(parents=True, exist_ok=True)
    write_private(record, json.dumps(pending).encode(), 0o600)


def note_rename(record: Path, old: str, new: str) -> None:
    """Write down a rename that is about to happen.

    Args:
        record: From :func:`renames_file`.
        old: The profile's name now.
        new: The name it gets.

    Raises:
        OSError: It could not be written.
    """
    # Chats an unfinished rename left behind go on to the newest name.
    earlier = {k: new if v == old else v for k, v in _pending(record).items()}
    _save(record, earlier | {old: new})


async def finish_renames(manager: SessionManager, record: Path) -> str:
    """Give the chats still on a renamed profile's old name the new one.

    Args:
        manager: Holds the live profiles and moves the chats.
        record: From :func:`renames_file`.

    Returns:
        The chats that still couldn't be saved, with why; "" when none.
    """
    pending, failed = _pending(record), []
    if not pending:
        return ""
    for old, new in list(pending.items()):
        # Else the rename never reached config.yaml, or was undone since.
        if new in manager.defaults.profiles and old not in manager.defaults.profiles:
            try:
                await manager.move_chats(old, new)
            except OSError as error:
                failed.append(str(error))
                continue
        del pending[old]
    try:
        _save(record, pending)
    except OSError:
        logger.exception("could not update %s", record)
    return ", ".join(failed)
