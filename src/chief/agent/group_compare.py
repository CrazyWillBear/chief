"""What one permission group gives beyond others, tools not registered yet included.

A group's globs and ``server:`` entries also stand for tools a server adds later, so
two groups are compared entry by entry, not only by the tools there are now.
"""

import re
from collections.abc import Callable, Iterable, Mapping

from chief.config.schema import ToolProfile
from chief.tools.registry import matches


def patterns(lists: Iterable[ToolProfile]) -> list[str]:
    """Every list's entries: they stand for tools no server registers now but may."""
    entries = [(*profile.allow, *profile.deny) for profile in lists]
    return ["*", *(pattern for entry in entries for pattern in entry)]


def servers_of(
    name: str, servers: Mapping[str, str], entries: Iterable[str]
) -> list[Mapping[str, str]]:
    """Say which server a tool is from, once for each it may turn out to be from.

    One not registered now may be from any server its name starts like, so groups are
    compared for each: a ``server:`` entry counts for it in some and not in others.

    Args:
        name: The tool's name.
        servers: Each registered MCP tool's server name.
        entries: The groups' entries, which name the servers that matter.

    Returns:
        Lookups like ``servers``, to match this one tool with.
    """
    if name in servers:
        return [servers]
    named = {e.removeprefix("server:") for e in entries if e.startswith("server:")}
    may_be = sorted(s for s in named if name.startswith(f"mcp_{s}_"))
    return [{}, *({name: server} for server in may_be)]


def open_gains(
    offered: ToolProfile,
    held: list[ToolProfile],
    known: set[str],
    say: Callable[[str], str | None],
) -> list[str]:
    """What a list's globs and ``server:`` entries offer beyond the lists held.

    That is of the tools not registered now. When in doubt it counts, as one held list
    must cover an entry alone. A tool's own name is not looked at: it is compared as a
    tool (:func:`servers_of`).

    Args:
        offered: The list.
        held: The lists the chat has now.
        known: Tools that are registered or switched off, which are compared by name.
        say: Puts an entry in words; None for one that does not matter.
    """
    words: list[str] = []
    for entry in offered.allow:
        if not _is_open(entry) or say(entry) is None:
            continue
        gains: list[list[str]] = [
            [
                word
                for deny in profile.deny
                if _leaves_out(deny, entry, offered)
                and deny not in known
                and (word := say(deny))
            ]
            for profile in held
            if _within(entry, profile.allow)
        ]
        uncovered = [say(entry) or ""]
        least = min(gains, key=len, default=uncovered)
        words += least
    return words


def _leaves_out(deny: str, entry: str, offered: ToolProfile) -> bool:
    """Whether a held list's ``deny`` may take out later tools that ``entry`` offers."""
    if _within(deny, offered.deny):
        return False
    if entry.startswith("server:"):
        return not deny.startswith("server:") or deny == entry
    if deny.startswith("server:"):
        # A server's tools are named after it, up to the first wildcard here.
        start = f"mcp_{deny.removeprefix('server:')}_"
        text = re.split(r"[*?[]", entry)[0]
        return text.startswith(start) or start.startswith(text)
    # Beside a glob, a denied tool's own name is compared already.
    return _is_open(deny)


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
