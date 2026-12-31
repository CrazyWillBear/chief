"""The owner's edit of an Instructions.md, a chat's or a squad's, from the web page."""

from pathlib import Path

from chief.persistence.session_files import (
    SESSION_INSTRUCTIONS_MAX_CHARS,
    read_instructions,
)
from chief.private_file import write_private


class InstructionsError(ValueError):
    """An edit that is refused; its text says why, for the owner."""


def replace_instructions(path: Path, text: str, before: str) -> None:
    """Replace an Instructions.md, if it still reads as it did when it was opened.

    Args:
        path: The file, which may not exist; its folder is made.
        text: The new text; blank clears it.
        before: The file's text as last read, which the new text replaces.

    Raises:
        InstructionsError: If the text is over the cap, or the file can't be read or
            no longer reads as ``before``.
        OSError: If its folder is a symlink, or the file cannot be written.
    """
    text = text.strip()
    if len(text) > SESSION_INSTRUCTIONS_MAX_CHARS:
        raise InstructionsError(
            f"the instructions are over {SESSION_INSTRUCTIONS_MAX_CHARS} "
            "characters; shorten them"
        )
    if path.parent.is_symlink():
        raise OSError(f"{path.parent} is a symlink, which is never written through")
    now, problem = read_instructions(path)
    if problem:
        # It reads as empty, so a save would lose text the owner never saw.
        raise InstructionsError(f"nothing was saved; fix the file first: {problem}")
    # The new text already there is the same save sent twice.
    if now not in (before.strip(), text):
        raise InstructionsError(
            "the instructions changed since you opened them, so nothing was saved; "
            "copy your text before you open them again"
        )
    path.parent.mkdir(parents=True, exist_ok=True)
    data = f"{text}\n" if text else ""
    write_private(path, data.encode(), 0o600, follow_link=False)
