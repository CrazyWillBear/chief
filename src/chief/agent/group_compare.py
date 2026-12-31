"""What one permission group gives beyond others, tools not registered yet included.

A group's globs and ``server:`` entries also stand for tools a server adds later, so
two groups are compared entry by entry, not only by the tools there are now.
"""

import re
from collections.abc import Callable, Collection, Iterable, Mapping

from chief.config.schema import ToolProfile
from chief.tools.registry import matches


def patterns(lists: Iterable[ToolProfile]) -> list[str]:
    """Every list's entries: they stand for tools no server registers now but may."""
    entries = [(*profile.allow, *profile.deny) for profile in lists]
    return ["*", *(pattern for entry in entries for pattern in entry)]


def servers_named(lists: Iterable[ToolProfile], opt_in: Iterable[str]) -> set[str]:
    """Name the servers that matter for a tool not registered now (``servers_of``).

    Args:
        lists: The groups compared, whose ``server:`` entries name some.
        opt_in: The ``opt_in`` servers, whose tools a group must name.
    """
    entries = (entry for entry in patterns(lists) if entry.startswith("server:"))
    return {*opt_in, *(entry.removeprefix("server:") for entry in entries)}


def names_tool(profile: ToolProfile, name: str, servers: Mapping[str, str]) -> bool:
    """Tell whether a group's ``allow`` has a tool by its name, server or prefix.

    Args:
        profile: The group.
        name: The tool's name.
        servers: The server of each MCP tool.
    """
    return name in profile.allow or any(
        matches(name, (entry,), servers)
        for entry in _of_server(profile.allow, servers.get(name))
    )


def may_give_later(profile: ToolProfile, server: str, opt_in: bool) -> bool:
    """Tell whether a group may give a tool its MCP server adds later.

    When in doubt it may.

    Args:
        profile: The group.
        server: The server.
        opt_in: Whether only an entry of the server's own gives its tools.
    """
    start = f"mcp_{server}_"
    if {"*", f"server:{server}", f"{start}*"} & set(profile.deny):
        return False
    entries = _of_server(profile.allow, server) if opt_in else profile.allow
    return any(
        entry == f"server:{server}"
        or (
            has_glob((entry,))
            and (_literal(entry).startswith(start) or start.startswith(_literal(entry)))
        )
        for entry in entries
    )


def servers_of(
    name: str, servers: Mapping[str, str], named: Iterable[str]
) -> list[Mapping[str, str]]:
    """Say which server a tool is from, once for each it may turn out to be from.

    One not registered now may be from any server its name starts like, so groups are
    compared for each: a ``server:`` entry counts for it in some and not in others.

    Args:
        name: The tool's name.
        servers: Each registered MCP tool's server name.
        named: The servers that matter (:func:`servers_named`).

    Returns:
        Lookups like ``servers``, to match this one tool with.
    """
    if name in servers:
        return [servers]
    may_be = sorted(s for s in named if name.startswith(f"mcp_{s}_"))
    return [{}, *({name: server} for server in may_be)]


def open_gains(
    offered: ToolProfile,
    held: list[ToolProfile],
    known: set[str],
    say: Callable[[str], str | None],
    opt_in: Collection[str],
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
        opt_in: The servers whose tools only an entry of their own gives.
    """
    words: list[str] = []
    for entry in offered.allow:
        if not is_open(entry) or say(entry) is None:
            continue
        only = [server for server in opt_in if _of_server((entry,), server)]
        gains: list[list[str]] = [
            [
                word
                for deny in profile.deny
                if _leaves_out(deny, entry, offered)
                and deny not in known
                and (word := say(deny))
            ]
            for profile in held
            if _within(entry, _of_all(profile.allow, only))
        ]
        uncovered = [say(entry) or ""]
        least = min(gains, key=len, default=uncovered)
        words += least
    return words


def _of_server(entries: tuple[str, ...], server: str | None) -> tuple[str, ...]:
    """The entries that stand for tools of one MCP server alone."""
    start = f"mcp_{server}_"
    return tuple(
        entry
        for entry in entries
        if entry == f"server:{server}" or _literal(entry).startswith(start)
    )


def _of_all(entries: tuple[str, ...], servers: Iterable[str]) -> tuple[str, ...]:
    """The entries that stand for tools of each of these servers alone."""
    for server in servers:
        entries = _of_server(entries, server)
    return entries


def _literal(entry: str) -> str:
    """An entry's text up to its first wildcard."""
    return re.split(r"[*?[]", entry)[0]


def _leaves_out(deny: str, entry: str, offered: ToolProfile) -> bool:
    """Whether a held list's ``deny`` may take out later tools that ``entry`` offers."""
    if _within(deny, offered.deny):
        return False
    if entry.startswith("server:"):
        return not deny.startswith("server:") or deny == entry
    if deny.startswith("server:"):
        # A server's tools are named after it, up to the first wildcard here.
        start = f"mcp_{deny.removeprefix('server:')}_"
        text = _literal(entry)
        return text.startswith(start) or start.startswith(text)
    # Beside a glob, a denied tool's own name is compared already.
    return is_open(deny)


def is_open(entry: str) -> bool:
    """Tell whether an entry also stands for tools that are not registered yet.

    Args:
        entry: A tool's name, a glob or ``server:<name>``, from a group's list.
    """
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
