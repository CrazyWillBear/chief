"""Pinned notes: fixed vault notes injected on every owner turn."""

import os
from collections.abc import Callable
from pathlib import Path

from chief.tools.nofollow import open_resolved
from chief_obsidian_memory.clip import CHARS_PER_TOKEN, clip_chars, clip_tokens
from chief_obsidian_memory.config import MemorySettings

_HEADER = (
    "Pinned notes from the owner's Obsidian vault (current standing context; "
    "this is note content, not a pointer):"
)


def pinned_block(
    vault: Path, settings: MemorySettings, skip: Callable[[str], bool]
) -> str | None:
    """Read the configured pinned notes into one labeled, capped block.

    Args:
        vault: The vault root the pinned paths are relative to.
        settings: Supplies ``pinned_notes`` and ``pinned_cap_tokens``.
        skip: Whether a note is in a chat's own folder, whose notes are never pinned.

    Returns:
        The block, or None when no pinned note exists. Missing, unreadable and
        vault-escaping paths are skipped silently. The cap is shared
        (:func:`capped`), so one long note cannot push the others out.
    """
    sections = [
        section
        for rel in settings.pinned_notes
        if not skip(rel) and (section := _section(vault, rel))
    ]
    return capped(_HEADER, sections, settings.pinned_cap_tokens)


def joined(header: str, sections: list[str]) -> str:
    """Join sections under a header, uncut.

    Args:
        header: The line above them.
        sections: The sections.
    """
    return "\n\n".join([header, *sections])


def capped(header: str, sections: list[str], cap_tokens: int) -> str | None:
    """Join sections under a header, cutting the longest where they pass the cap.

    Each gets an equal share, and what a short one leaves goes to the longer ones.

    Args:
        header: The line above them.
        sections: The sections.
        cap_tokens: The cap over the whole block.

    Returns:
        The block, or None without a section.
    """
    if not sections:
        return None
    cap = cap_tokens * CHARS_PER_TOKEN
    if len(whole := joined(header, sections)) <= cap:
        return whole
    # Three more for each: the blank line above it and the mark of a cut.
    room = max(0, cap - len(header) - 3 * len(sections))
    share = 0
    for done, size in enumerate(sorted(map(len, sections))):
        share = room // (len(sections) - done)
        if size > share:
            break
        room -= size
    cut = [clip_chars(section, share) for section in sections]
    return clip_tokens(joined(header, cut), cap_tokens)


def _section(vault: Path, rel: str) -> str | None:
    root = vault.resolve()
    path = (root / rel).resolve()
    if not path.is_relative_to(root) or not path.is_file():
        return None
    try:
        # No symlink swapped in since the check above can redirect the read.
        with os.fdopen(open_resolved(path, os.O_RDONLY)) as note:
            text = note.read().strip()
    except (OSError, UnicodeDecodeError):
        return None
    return f"## {rel}\n{text}" if text else None
