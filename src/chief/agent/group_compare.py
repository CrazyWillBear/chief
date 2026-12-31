"""What one permission group gives beyond others, tools not registered yet included.

A group's globs and ``server:`` entries also stand for tools a server adds later, so
two groups are compared entry by entry, not only by the tools there are now.
"""

import re
from collections.abc import Callable, Collection, Iterable

from chief.config.schema import ToolProfile
from chief.tools.registry import matches


def patterns(lists: Iterable[ToolProfile]) -> list[str]:
    """Every list's entries: they stand for tools no server registers now but may."""
    entries = [(*profile.allow, *profile.deny) for profile in lists]
    return ["*", *(pattern for entry in entries for pattern in entry)]


def open_gains(
    offered: ToolProfile,
    held: list[ToolProfile],
    known: set[str],
    say: Callable[[str], str | None],
    opt_in: Collection[str],
) -> list[str]:
    """What a list offers beyond the lists held, of the tools not registered now.

    That is its globs, its ``server:`` entries, and a server's tools it names. When in
    doubt it counts, as one held list must cover an entry alone.

    Args:
        offered: The list.
        held: The lists the chat has now.
        known: Tools that are registered or switched off, which are compared by name.
        say: Puts an entry in words; None for one that does not matter.
        opt_in: The servers whose tools only an entry of their own gives.
    """
    words: list[str] = []
    for entry in offered.allow:
        if entry in known or say(entry) is None:
            continue
        only = next((s for s in opt_in if of_server((entry,), s)), None)
        gains: list[list[str]] = [
            [
                word
                for deny in profile.deny
                if _leaves_out(deny, entry, profile, offered)
                and deny not in known
                and (word := say(deny))
            ]
            for profile in held
            if _within(entry, of_server(profile.allow, only) if only else profile.allow)
        ]
        # A tool's own name that no list held lets in is compared already.
        uncovered = [say(entry) or ""] if only or _is_open(entry) else []
        least = min(gains, key=len, default=uncovered)
        words += least
    return words


def of_server(entries: tuple[str, ...], server: str | None) -> tuple[str, ...]:
    """The entries that stand for tools of one MCP server alone."""
    start = f"mcp_{server}_"
    return tuple(
        entry
        for entry in entries
        if entry == f"server:{server}" or _literal(entry).startswith(start)
    )


def _literal(entry: str) -> str:
    """An entry's text up to its first wildcard."""
    return re.split(r"[*?[]", entry)[0]


def _leaves_out(deny: str, entry: str, held: ToolProfile, offered: ToolProfile) -> bool:
    """Whether a held list's ``deny`` may take out later tools that ``entry`` offers."""
    named = not _is_open(entry)
    if deny.startswith("server:"):
        # A server's tools are named after it, up to the first wildcard here.
        start = f"mcp_{deny.removeprefix('server:')}_"
        text = _literal(entry)
        if entry.startswith("server:"):
            touches = entry == deny
        else:
            touches = text.startswith(start) or (not named and start.startswith(text))
        if named:  # its own name in a list's allow beats the server's entry there
            return touches and entry not in held.allow
        return touches and not _within(deny, offered.deny)
    # Beside a glob or a tool's name, a denied tool's own name is compared already.
    compared = not _is_open(deny) and not entry.startswith("server:")
    return not named and not compared and not _within(deny, offered.deny)


def _is_open(entry: str) -> bool:
    """Whether an entry also stands for tools that are not registered yet."""
    return entry.startswith("server:") or has_glob((entry,))


def _within(entry: str, patterns: tuple[str, ...]) -> bool:
    """Whether one of the patterns surely matches all that ``entry`` does."""
    if entry in patterns or "*" in patterns:
        return True
    # A `[` set's letters are not the entry's text, and no glob is a server's name.
    if "[" in entry or entry.startswith("server:"):
        return False
    # Only a `*` can take in the entry's own wildcards.
    stars = [pattern for pattern in patterns if not set(pattern) & set("?[")]
    return matches(entry, tuple(stars))


def has_glob(patterns: tuple[str, ...]) -> bool:
    """Whether any pattern is more than one tool's name."""
    return any(char in pattern for pattern in patterns for char in "*?[")
