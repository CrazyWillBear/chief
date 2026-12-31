"""Pinned notes: fixed vault notes injected on every owner turn."""

import os
from pathlib import Path

from chief.tools.nofollow import open_resolved
from chief_obsidian_memory.clip import CHARS_PER_TOKEN, clip_chars, clip_tokens
from chief_obsidian_memory.config import MemorySettings

_HEADER = (
    "Pinned notes from the owner's Obsidian vault (current standing context; "
    "this is note content, not a pointer):"
)


def pinned_block(vault: Path, settings: MemorySettings) -> str | None:
    """Read the configured pinned notes into one labeled, capped block.

    Args:
        vault: The vault root the pinned paths are relative to.
        settings: Supplies ``pinned_notes`` and ``pinned_cap_tokens``.

    Returns:
        The block, or None when no pinned note exists. Missing, unreadable and
        vault-escaping paths are skipped silently. Each note gets an equal share
        of the cap, so one long note cannot push the others out.
    """
    sections = [s for rel in settings.pinned_notes if (s := _section(vault, rel))]
    return capped(_HEADER, sections, settings.pinned_cap_tokens)


def capped(header: str, sections: list[str], cap_tokens: int) -> str | None:
    """Join sections under a header, each with an equal share of the cap.

    Args:
        header: The line above them.
        sections: The sections.
        cap_tokens: The cap over the whole block.

    Returns:
        The block, or None without a section.
    """
    if not sections:
        return None
    room = cap_tokens * CHARS_PER_TOKEN - len(header)
    share = max(0, room) // len(sections)
    body = "\n\n".join(clip_chars(section, share) for section in sections)
    return clip_tokens(f"{header}\n\n{body}", cap_tokens)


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
