"""A checked edit of an Instructions.md or Soul.md.

The web page's edit of a chat's or a squad's, and chief's approved suggestion for
the global file or its Soul.
"""

from pathlib import Path

from chief.persistence.session_files import (
    SESSION_INSTRUCTIONS_MAX_CHARS,
    read_instructions,
)
from chief.private_file import write_private


class InstructionsError(ValueError):
    """An edit that is refused; its text says why, for the owner."""


class InstructionsChanged(InstructionsError):
    """The file no longer reads as it did when it was opened."""


def check_instructions(name: str, text: str, before: str) -> None:
    """Refuse a text over the cap that is also longer than the one it replaces.

    Args:
        name: The file's name, which the refusal gives.
        text: The new text.
        before: The text it replaces.

    Raises:
        InstructionsError: If it is too long.
    """
    limit = max(SESSION_INSTRUCTIONS_MAX_CHARS, len(before.strip()))
    if len(text.strip()) > limit:
        raise InstructionsError(f"{name} is over {limit} characters; shorten it")


def replace_instructions(
    path: Path, text: str, before: str, *, in_place: bool = False
) -> None:
    """Replace an Instructions.md, if it still reads as it did when it was opened.

    Args:
        path: The file, which may not exist; its folder is made.
        text: The new text; blank clears it.
        before: The file's text as last read, which the new text replaces.
        in_place: Keep the file's inode (see :func:`write_private`).

    Raises:
        InstructionsError: If the text is too long (:func:`check_instructions`), or
            the file can't be read or no longer reads as ``before``.
        OSError: If its folder is a symlink, or the file cannot be written.
    """
    text = text.strip()
    check_instructions(path.name, text, before)
    if path.parent.is_symlink():
        raise OSError(f"{path.parent} is a symlink, which is never written through")
    now, problem = read_instructions(path)
    if problem:
        # It reads as empty, so a save would lose text the owner never saw.
        raise InstructionsError(f"nothing was saved; fix the file first: {problem}")
    # The new text already there is the same save sent twice.
    if now not in (before.strip(), text):
        raise InstructionsChanged(
            f"{path.name} changed since you opened it, so nothing was saved; "
            "copy your text before you open it again"
        )
    path.parent.mkdir(parents=True, exist_ok=True)
    data = f"{text}\n" if text else ""
    write_private(path, data.encode(), 0o600, follow_link=False, in_place=in_place)
