"""What the owner's choices for a chat's tools come to in the chat's settings file.

The owner picks On, Ask or Off for one tool, several, or a whole MCP server
(``server:<name>``), or ``default`` for what the chat's permission groups give. A
choice that is just that is written nowhere, so the tool goes on following the groups.
"""

from collections.abc import Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from chief.persistence.session_files import ToolPlace

SERVER = "server:"
STATES = ("off", "ask", "on")  # from narrowest to widest
DEFAULT = "default"
_OFF: tuple[ToolPlace, ...] = ("off",)

# A tool as ``SettingsView.tools`` gives it.
Row = Mapping[str, Any]


class UnknownToolError(LookupError):
    """A name that is no tool or server the chat's panel shows."""


class FixedToolError(ValueError):
    """A tool that can't be changed in this chat."""


@dataclass(frozen=True)
class Choices:
    """What to write, and what it would let the chat do that it can't now.

    Attributes:
        places: Each name's entries, for ``SessionFiles.set_tools``.
        wider: The tools the chat would use with fewer questions, or at all, each with
            its new state; ``server:<name>`` is a server with no tool there now.
    """

    places: dict[str, Collection[ToolPlace]]
    wider: dict[str, str]


def settle(
    picks: Mapping[str, str],
    rows: Sequence[Row],
    *,
    servers_off: Collection[str],
    switched_on: Iterable[str],
    asked: Collection[str],
) -> Choices:
    """Say what the owner's picks come to.

    Args:
        picks: Each tool or ``server:<name>`` picked, and its state or ``default``. A
            tool named beside its server has its own pick.
        rows: Every tool of the chat.
        servers_off: The servers that are off in the chat as a whole.
        switched_on: The tools its file adds by name, registered now or not.
        asked: The names its file asks of every call.

    Raises:
        UnknownToolError: A pick names neither a tool nor a server of the chat.
        FixedToolError: A tool picked by its name can't be changed there.
    """
    shut = set(servers_off)
    places: dict[str, Collection[ToolPlace]] = {}
    wider: dict[str, str] = {}
    chosen: dict[str, str] = {}
    by_name = {row["name"]: row for row in rows}
    server_of = {r["name"]: r["group"] for r in rows if r["group"] != "MCP tools"}
    servers = {*server_of.values(), *servers_off}
    servers |= {p.removeprefix(SERVER) for p in picks if p.startswith(SERVER)}
    for pick, state in picks.items():
        if not pick.startswith(SERVER):
            continue
        server = pick.removeprefix(SERVER)
        tools = [row["name"] for row in rows if row["group"] == server]
        if not tools and server not in servers_off:
            raise UnknownToolError(pick)
        if state == "off":
            shut.add(server)
            places[pick] = _OFF
            # One added by name while its server was there would stay on past this.
            for name in switched_on:
                if _server(name, server_of, servers) == server:
                    # Only its offer goes: dropping its question would widen it.
                    kept: tuple[ToolPlace, ...] = ("ask",) if name in asked else ()
                    places[name] = kept
        else:
            shut.discard(server)
            places[pick] = ()
            if not tools:
                wider[pick] = "on"
        chosen |= {name: state for name in tools if by_name[name]["editable"]}
    for name, state in picks.items():
        if name.startswith(SERVER):
            continue
        if name not in by_name:
            raise UnknownToolError(name)
        if by_name[name]["fixed"] or not by_name[name]["editable"]:
            raise FixedToolError(name)
        chosen[name] = state
    for name, state in chosen.items():
        row = by_name[name]
        want = row["base"] if state == DEFAULT else state
        places[name] = _places(
            want, row["base"], shut=row["group"] in shut, sends=row["sends"]
        )
        if STATES.index(want) > STATES.index(row["state"]):
            wider[name] = want
    return Choices(places, wider)


def _server(name: str, known: Mapping[str, str], servers: Iterable[str]) -> str | None:
    """A tool's server; for one not there now, the longest its name starts like."""
    if name in known:
        return known[name]
    like = (server for server in servers if name.startswith(f"mcp_{server}_"))
    return max(like, key=len, default=None)


def _places(want: str, base: str, *, shut: bool, sends: bool) -> tuple[ToolPlace, ...]:
    """The entries that make a tool ``want``, where its groups give it ``base``.

    ``shut`` says its whole server is off, which only its own ``on`` gets past.
    ``sends`` says it is ``send_msg`` in a chat with other people, which asks until the
    owner lets it message their own chats.
    """
    if want == "off":
        return () if shut or base == "off" else _OFF
    if want == base and not shut:
        return ()
    offered: tuple[ToolPlace, ...] = ("on",) if shut or base == "off" else ()
    if want == "ask":
        return (*offered, "ask")
    return (*offered, "unasked") if sends else offered
