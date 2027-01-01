"""Which tools a session is offered, from its Settings.yaml ``tools`` block.

styleguide: file-length — what a block offers and what a change would add to it must
read the groups by the same rules, which a split would put in two files.

``set`` names a permission group (called a list here), or several (a built-in one, or
one of config's ``tool_profiles``), which add up: a tool is offered if any of them
admits it, and a list's ``deny`` counts only inside that list. An entry is a tool name,
a glob, or ``server:<name>`` for one MCP server's tools. ``on`` adds extra names on top
of the lists, and ``off`` takes names away whatever the lists say, each marked with the
session that took it. ``server:<name>`` in ``off`` takes all of a server's tools, those
it adds later too, but not one that is in ``on`` by its own name. A chat that names no
list takes ``full``, or ``texting`` if it has other people (anyone but the owner) in it.
A list that is unknown, or gives neither a tool nor a permission, is skipped and the
owner told once. The owner's own chat always keeps the reporting tools. With no list
left it is offered those and its ``on`` tools, with a bad block those alone; a chat with
other people is then offered nothing, unless it names no list at all (``set: []``),
which leaves its ``on`` tools. Only the owner picks a chat's lists, so they may offer it
anything; ``steer_words`` says what the panel warns about. The block is read live, so an
edit applies to the next model call, and so does a change to the groups
(``set_profiles``). A package may give a chat with other people an MCP tool on top.
"""

from collections.abc import Callable, Collection, Mapping, Sequence
from dataclasses import replace
from functools import partial
from typing import Any, Literal

from chief.agent.group_compare import (
    has_glob,
    may_give_later,
    names_tool,
    open_gains,
    patterns,
    servers_named,
    servers_of,
)
from chief.agent.reply_reminder import GROUP_CHAT
from chief.agent.steering import (
    EXA,
    PERMISSION_WORDS,
    SENDS_UNASKED,
    STEERS,
    STEERS_OTHER,
    permission_words,
    steer_words,
    worst_first,
)
from chief.agent.tool_blocks import (
    Block,
    off_tools,
    set_names,
    taken,
    tools_named,
)
from chief.agent.tool_names import FINISH, SEND_MSG, SQUAD_TASK
from chief.config.schema import FULL, TEXTING, ToolProfile
from chief.permissions import Permissions, narrower, widest
from chief.persistence.session_files import LOCKED_TOOLS, SessionFiles
from chief.recipients import REPLY
from chief.skills import LOAD_SKILL
from chief.tools.registry import group_admits, matches

# Tools an owner's session always keeps: reporting back, and talking to the owner or
# a peer. Taking one away would leave a session unable to report.
REPORTING_TOOLS = frozenset({FINISH, SQUAD_TASK, GROUP_CHAT, SEND_MSG})

_Lists = Mapping[str, ToolProfile]
_BASIC = (
    EXA,
    LOAD_SKILL,
    "text_owner",
    "withdraw_approval",
    *sorted(REPORTING_TOOLS),
)
_FILE_OPS = ("read_file", "write_file", "edit_file")
# The built-in lists. config's tool_profiles may redefine any (config/coerce.py).
BUILT_IN_LISTS = {
    TEXTING: ToolProfile(allow=(REPLY, EXA, SEND_MSG)),
    "basic": ToolProfile(allow=_BASIC),
    "file-ops": ToolProfile(allow=_FILE_OPS),
    "developer": ToolProfile(allow=(*_BASIC, *_FILE_OPS, "shell", "spawn_agent")),
    FULL: ToolProfile(allow=("*",), permissions=Permissions(chats="all")),
}


def always_offered(name: str, *, other_people: bool) -> bool:
    """Tell whether a session keeps a tool whatever its ``tools`` block says.

    Args:
        name: The tool's name.
        other_people: Whether the session's chat reaches anyone but the owner.
    """
    return name in REPORTING_TOOLS and not other_people


class ToolSets:
    """Answers which tools a session is offered now; see the module docstring."""

    def __init__(
        self,
        files: SessionFiles,
        profiles: Mapping[str, ToolProfile] | None = None,
        servers: Mapping[str, str] | None = None,
        package_lists: Mapping[str, ToolProfile] | None = None,
        opt_in: Collection[str] = (),
        chat_tools: Callable[[str], Collection[str]] = lambda _thread: (),
    ) -> None:
        """Create the answerer over a chat's settings.

        Args:
            files: The per-chat settings store the ``tools`` block lives in.
            profiles: The configured ``tool_profiles``; the built-in lists are
                kept under names they do not redefine.
            servers: Each MCP tool's server name (live), for ``server:`` entries.
            package_lists: The lists packages registered; one named like a
                built-in or configured list is not used.
            opt_in: The MCP servers whose tools only a list that names them gives
                (live).
            chat_tools: The MCP tools packages give a chat with other people.
        """
        self._files = files
        self._servers = {} if servers is None else servers
        self._opt_in = opt_in
        self._chat_tools = chat_tools
        self._shipped = {**(package_lists or {}), **BUILT_IN_LISTS}
        self._lists = {**self._shipped, **(profiles or {})}
        # The (session, list) pairs the owner has been told are skipped.
        self._told: set[tuple[str, str]] = set()

    @property
    def full_is_everything(self) -> bool:
        """Whether ``full`` leaves no tool out, as chief ships it."""
        full = self._lists[FULL]
        return "*" in full.allow and not full.deny

    def offers(self, group: str, name: str, shown: tuple[str, ...] = ()) -> bool:
        """Tell whether a list has a tool, whatever any session's settings say.

        Args:
            group: The list's name; one that can't be used has none.
            name: The tool's name.
            shown: The ``opt_in`` tools a list need not name, as a session's globs.
        """
        return any(
            self._gives_tool(profile, name, self._servers, shown)
            for profile in self._usable([group])
        )

    @property
    def lists(self) -> Mapping[str, ToolProfile]:
        """Every list by name, kept up to date in place."""
        return self._lists

    def with_profiles(self, profiles: Mapping[str, ToolProfile]) -> _Lists:
        """Return every list by name as it would be with other ``tool_profiles``.

        Args:
            profiles: The configured lists, which win over the shipped ones.
        """
        return {**self._shipped, **profiles}

    def set_profiles(self, profiles: Mapping[str, ToolProfile]) -> None:
        """Replace the configured lists, for every chat's next model call.

        Args:
            profiles: The new ``tool_profiles``.
        """
        lists = self.with_profiles(profiles)
        self._lists.clear()
        self._lists.update(lists)

    def admits(self, thread_key: str, name: str, *, other_people: bool) -> bool:
        """Tell whether a session is offered a tool now.

        Args:
            thread_key: The session.
            name: The tool's name.
            other_people: Whether the session's chat reaches anyone but the owner.
        """
        if always_offered(name, other_people=other_people):
            return True
        ways = (self._listed, self.package_gives)
        offered = any(way(thread_key, name, other_people=other_people) for way in ways)
        return offered and not taken(self._files.tools(thread_key), name, self._servers)

    def package_gives(self, thread_key: str, name: str, *, other_people: bool) -> bool:
        """Whether a package gives a chat this MCP tool, on top of lists it can use."""
        return (
            other_people
            and name in self._servers
            and name in self._chat_tools(thread_key)
            and bool(self._profiles(self._files.tools(thread_key), other_people=True))
        )

    def gives_later(self, thread_key: str, server: str) -> list[str]:
        """Name a stranger chat's lists that may give an MCP server's later tools.

        Args:
            thread_key: The chat.
            server: The server.
        """
        opt_in = server in self._opt_in
        return [
            name
            for name in self.chosen(thread_key, other_people=True)
            if any(may_give_later(p, server, opt_in) for p in self._usable([name]))
        ]

    def package_gains(self, thread_key: str, names: list[str]) -> list[str]:
        """Name the tools packages would give back to a chat with other people.

        They give them only to a chat with a list it can use, so one with none gets
        them again along with its next.

        Args:
            thread_key: The chat.
            names: The lists it would be on.
        """
        block = self._files.tools(thread_key)
        after = {**(block or {}), "set": names}
        if self._profiles(block, other_people=True) or not self._profiles(
            after, other_people=True
        ):
            return []
        return sorted(
            name
            for name in self._chat_tools(thread_key)
            if name in self._servers and not taken(after, name, self._servers)
        )

    def server_of(self, name: str) -> str:
        """Name the MCP server a tool is from.

        Args:
            name: The tool's name.
        """
        return self._servers.get(name, "unknown server")

    def is_opt_in(self, name: str) -> bool:
        """Tell whether a tool is an ``opt_in`` server's.

        Args:
            name: The tool's name.
        """
        return self._servers.get(name) in self._opt_in

    def names_tool(self, thread_key: str, name: str, *, other_people: bool) -> bool:
        """Tell whether a session's lists or ``on`` name an MCP tool or its server.

        That gives it a tool of an ``opt_in`` server, which ``*`` and ``mcp_*`` don't.

        Args:
            thread_key: The session.
            name: The tool's name.
            other_people: Whether the session's chat reaches anyone but the owner.
        """
        if self.package_gives(thread_key, name, other_people=other_people):
            return True
        block = self._files.tools(thread_key)
        return name in tools_named(block, "on") or any(
            names_tool(profile, name, self._servers) and self._admits(profile, name)
            for profile in self._profiles(block, other_people=other_people)
        )

    def _gives_tool(
        self,
        profile: ToolProfile,
        name: str,
        servers: Mapping[str, str],
        shown: tuple[str, ...] = (),
    ) -> bool:
        """Whether a list gives a chat a tool, an ``opt_in`` server's too.

        ``shown`` is what the chat's own list of such tools has.
        """
        return self._admits(profile, name, servers) and (
            servers.get(name) not in self._opt_in
            or matches(name, shown)
            or names_tool(profile, name, servers)
        )

    def _listed(self, thread_key: str, name: str, *, other_people: bool) -> bool:
        """Whether a session's lists and ``on`` offer a tool, whatever is off."""
        self._tell_skipped(thread_key, other_people=other_people)
        return self._block_lists(
            self._files.tools(thread_key), name, other_people=other_people
        )

    def _block_lists(
        self,
        block: Block,
        name: str,
        *,
        other_people: bool,
        lists: _Lists | None = None,
        servers: Mapping[str, str] | None = None,
        shown: tuple[str, ...] = (),
    ) -> bool:
        """Whether a ``tools`` block's lists and ``on`` offer a tool.

        With ``servers``, to compare blocks: the server the tool may be from, whose
        tools count only where they are named if it is an ``opt_in`` one.
        """
        if block is LOCKED_TOOLS:
            return False
        names = set_names(block, other_people=other_people)
        profiles = self._usable(names, lists)
        # Names that can't be used are a mistake; naming none is the owner's choice.
        if other_people and names and not profiles:
            return False
        return name in tools_named(block, "on") or any(
            self._admits(p, name)
            if servers is None
            else self._gives_tool(p, name, servers, shown)
            for p in profiles
        )

    def permissions(
        self, thread_key: str, *, other_people: bool, cut_off: bool = False
    ) -> Permissions:
        """Say what a session may reach now, every entry of it.

        Its own ``permissions`` entry decides, else the widest of the default and
        what its lists give.

        Args:
            thread_key: The session.
            other_people: Whether the session's chat reaches anyone but the owner.
            cut_off: Whether it is in a squad with members' talk off, where its
                lists alone give it no more than the default.
        """
        block = LOCKED_TOOLS if cut_off else self._files.tools(thread_key)
        given = self.given(block, other_people=other_people)
        return replace(given, **self._own(thread_key))

    def _own(self, thread_key: str) -> dict[str, Any]:
        """The ``permissions`` entries of the session itself, which beat its lists'."""
        return dict(self._files.permissions(thread_key).entries())

    def given(
        self, block: Block, *, other_people: bool, lists: _Lists | None = None
    ) -> Permissions:
        """Say what a ``tools`` block's lists let a session reach, every entry of it.

        Args:
            block: The block; None names no list.
            other_people: Whether the session's chat reaches anyone but the owner.
            lists: Every list by name, where a change would leave others.
        """
        profiles = self._profiles(block, other_people=other_people, lists=lists)
        return widest(
            (profile.permissions for profile in profiles), other_people=other_people
        )

    def _tell_skipped(self, thread_key: str, *, other_people: bool) -> None:
        """Tell the owner once of each list a session names that can't be used."""
        for name in self.skipped(thread_key, other_people=other_people):
            if (thread_key, name) not in self._told:
                self._told.add((thread_key, name))
                self._files.add_problem(
                    thread_key,
                    f"{self._files.settings_path(thread_key)}: permission "
                    f"group {name!r} is not defined, or gives nothing — skipped",
                )

    def offers_more(
        self, block: Block, target: str, tool_names: list[str], *, other_people: bool
    ) -> bool:
        """Tell whether a ``tools`` block's lists give more than ``target``'s do.

        That is a tool, or a wider permission. A tool only switched off in ``target``
        does not count.

        Args:
            block: The block a new chat would get, None for none.
            target: The session to compare it with.
            tool_names: Every registered tool's name.
            other_people: Whether ``target``'s chat reaches anyone but the owner.
        """
        held = self.given(self._files.tools(target), other_people=other_people)
        given = self.given(block, other_people=other_people)
        if widest([held, given], other_people=other_people) != held:
            return True
        now = self._files.tools(target)
        lists = self._profiles(self._files.tools(target), other_people=other_people)
        known = {*tool_names, *off_tools(block)}
        named = servers_named(self._lists.values(), self._opt_in)
        if any(
            open_gains(profile, lists, known, str, self._opt_in)
            for profile in self._profiles(block, other_people=other_people)
        ):
            return True
        return any(
            not taken(block, name, self._servers)
            and not always_offered(name, other_people=other_people)
            and self._adds(now, block, name, named, other_people=other_people)
            for name in (
                *tool_names,
                *patterns(self._lists.values()),
                *tools_named(block, "on"),
            )
        )

    def _adds(
        self,
        before: Block,
        after: Block,
        name: str,
        named: Collection[str],
        *,
        other_people: bool,
        lists: _Lists | None = None,
        shown: tuple[str, ...] = (),
    ) -> list[Mapping[str, str]]:
        """Where a block offers a tool, by ``lists``, and the one before doesn't.

        Each is a lookup of the server the tool may be from (``servers_of``).
        """
        offers = partial(
            self._block_lists, name=name, other_people=other_people, shown=shown
        )
        return [
            servers
            for servers in servers_of(name, self._servers, named)
            if offers(after, lists=lists, servers=servers)
            and not offers(before, servers=servers)
        ]

    def newly_steerable(
        self,
        thread_key: str | None,
        names: list[str],
        lists: Mapping[str, ToolProfile],
        tool_names: list[str],
    ) -> list[str]:
        """Say in words what a change of lists would newly let a chat's people steer.

        That is a tool, or a wider permission. A tool switched off in the chat stays
        off, and its own ``permissions`` beat its lists, so neither counts.

        Args:
            thread_key: A chat with other people in it; None for one made later,
                which has no settings yet.
            names: The lists it would be offered from.
            lists: Every list by name, as the change would leave them.
            tool_names: Every registered tool's name.
        """
        block = None if thread_key is None else self._files.tools(thread_key)
        after = block if block is LOCKED_TOOLS else {**(block or {}), "set": names}
        shown = () if thread_key is None else self._files.mcp(thread_key, "shown")
        words = self._gains(block, after, lists, tool_names, shown)
        # Asked of a cut-off squad member too: once it leaves, nothing asks again.
        for name in () if thread_key is None else self._own(thread_key):
            words.pop(PERMISSION_WORDS[name][1], None)
        return list(words)

    def widened(
        self, lists: Mapping[str, ToolProfile], tool_names: list[str]
    ) -> list[str]:
        """Name the lists that would let the people of a chat on them steer more.

        It is asked for chats whose settings can't be read, so each may have been shown
        an ``opt_in`` tool or not, and may message the owner's chats unasked.

        Args:
            lists: Every list by name, as the change would leave them.
            tool_names: Every registered tool's name.
        """
        blocks = {name: {"set": name, "unasked": [SEND_MSG]} for name in lists}
        return [
            name
            for name, block in blocks.items()
            if any(
                self._gains(block, block, lists, tool_names, shown)
                for shown in ((), ("*",))
            )
        ]

    def _gains(
        self,
        before: Block,
        after: Block,
        lists: _Lists,
        tool_names: list[str],
        shown: tuple[str, ...] = (),
    ) -> dict[str, None]:
        """What a block offers with ``lists`` that the one before does not now.

        In words, each once and in order. ``shown`` is the chat's own list of opt_in
        tools, which count as given where a group only lets them in.
        """
        listed = [*self._lists.values(), *lists.values()]
        candidates = (*tool_names, *patterns(listed))
        named = servers_named(listed, self._opt_in)
        unasked = tools_named(after, "unasked")  # send_msg, which is else no steering
        words = [
            SENDS_UNASKED if name in unasked else steer_words(name, servers)
            for name in candidates
            if not taken(before, name, self._servers)
            for servers in self._adds(
                before, after, name, named, other_people=True, lists=lists, shown=shown
            )
        ]
        held = self._profiles(before, other_people=True)
        offered = self._profiles(after, other_people=True, lists=lists)
        known = {*tool_names, *off_tools(before)}
        words += [
            word
            for p in offered
            for word in open_gains(p, held, known, steer_words, self._opt_in)
        ]
        given = self.given(after, other_people=True, lists=lists)
        words += permission_words(given, self.given(before, other_people=True))
        return dict.fromkeys(filter(None, words))

    def steerable(
        self, names: list[str], on: Sequence[str] = (), own: Permissions | None = None
    ) -> list[str]:
        """Say in words what lists together would let a chat's people steer.

        Args:
            names: The lists.
            on: The tools the chat has on top of them.
            own: The chat's own ``permissions``, which beat the lists'.
        """
        words = [steer_words(tool, self._servers) for tool in on]
        for profile in self._usable(names):
            globbed = has_glob(profile.allow)
            tools = STEERS if globbed else worst_first(profile.allow)
            words += [
                steer_words(tool) for tool in tools if self._admits(profile, tool)
            ]
            if globbed:
                # A pattern also offers tools that are not registered yet.
                words.append(STEERS_OTHER)
        given = self.given({"set": names}, other_people=True)
        held: dict[str, Any] = dict(own.entries()) if own else {}
        words += permission_words(replace(given, **held))
        return list(dict.fromkeys(filter(None, words)))

    def chosen(self, thread_key: str, *, other_people: bool) -> list[str]:
        """Return the list names a session is offered from.

        Args:
            thread_key: The session.
            other_people: Whether the session's chat reaches anyone but the owner;
                with no list named, such a chat takes ``texting``, another ``full``.
        """
        return set_names(self._files.tools(thread_key), other_people=other_people)

    def all_of(self, names: Sequence[str], group: str) -> bool:
        """Tell whether lists together offer every tool that another one does.

        Tools a server adds later count too, and when in doubt they are not covered.

        Args:
            names: The lists held.
            group: The other one.
        """
        if group in names:
            return True
        held, other = self._usable(names), self._lists.get(group)
        if other is None or open_gains(other, held, set(), str, self._opt_in):
            return False
        entries = patterns([*held, other])
        named = servers_named([*held, other], self._opt_in)
        return not any(
            self._gives_tool(other, name, servers)
            and not any(self._gives_tool(p, name, servers) for p in held)
            for name in {*self._servers, *entries}
            for servers in servers_of(name, self._servers, named)
        )

    def covers(self, names: Sequence[str], group: str, *, other_people: bool) -> bool:
        """Tell whether lists together give all that a usable one does.

        That is every tool, as ``all_of`` tells it, and no wider permission.

        Args:
            names: The lists held.
            group: The other one.
            other_people: Whether the chat they are for reaches anyone but the owner.
        """
        held = self.given({"set": list(names)}, other_people=other_people)
        more = self.given({"set": group}, other_people=other_people)
        return (
            not self.unusable([group])
            and self.all_of(names, group)
            and widest([held, more], other_people=other_people) == held
        )

    def beyond(
        self,
        groups: Sequence[str],
        names: Sequence[str],
        on: Collection[str],
        own: Permissions,
        *,
        other_people: bool,
    ) -> list[str]:
        """Say what a chat has that a squad's starting permission groups don't cover.

        A chat with other people may always have ``texting``.

        Args:
            groups: The squad's groups; with none, nothing is past them.
            names: The lists the chat is on.
            on: The tools switched on in it, on top of its lists.
            own: Its own ``permissions``.
            other_people: Whether it reaches anyone but the owner.

        Returns:
            Each thing in words; empty when they cover it all.
        """
        if not groups:
            return []
        allowed = [*groups, TEXTING] if other_people else list(groups)
        wider = [
            f"group {name}"
            for name in names
            if not self.unusable([name])
            and not self.covers(allowed, name, other_people=other_people)
        ]
        wider += [
            f"tool {tool}"
            for tool in on
            if not any(self.offers(group, tool) for group in allowed)
        ]
        held = self.given({"set": allowed}, other_people=other_people)
        past = narrower(held, widest([held, own], other_people=other_people))
        return wider + [f"{name} {own.entries()[name]}" for name in past]

    def skipped(self, thread_key: str, *, other_people: bool) -> list[str]:
        """Return the lists a session names that are unknown or give nothing.

        Args:
            thread_key: The session.
            other_people: As for ``chosen``.
        """
        return self.unusable(self.chosen(thread_key, other_people=other_people))

    def unusable(self, names: Sequence[str]) -> list[str]:
        """Return the names that are unknown or give nothing, in the order given.

        Args:
            names: The list names to check.
        """
        return [name for name in names if not self._usable([name])]

    def list_names(self) -> list[str]:
        """Return the names of the lists a chat can be given, sorted."""
        return sorted(name for name, profile in self._lists.items() if _gives(profile))

    def added(self, thread_key: str, how: Literal["on", "unasked"] = "on") -> list[str]:
        """Return the tools a session's own block names, on top of its lists.

        Args:
            thread_key: The session.
            how: ``on`` for those it is offered, ``unasked`` for those that message the
                owner's own chats with no card.
        """
        return tools_named(self._files.tools(thread_key), how)

    def off(self, thread_key: str) -> dict[str, str]:
        """Return the tools taken from a session, each with who took it.

        Args:
            thread_key: The session.
        """
        return off_tools(self._files.tools(thread_key))

    def _profiles(
        self, block: Block, *, other_people: bool, lists: _Lists | None = None
    ) -> list[ToolProfile]:
        """Return the lists a ``tools`` block offers from, less the servers it takes.

        None for a bad block.
        """
        if block is LOCKED_TOOLS:
            return []
        off = off_tools(block)
        return [
            replace(p, allow=tuple(entry for entry in p.allow if entry not in off))
            for p in self._usable(set_names(block, other_people=other_people), lists)
        ]

    def _usable(
        self, names: Sequence[str], lists: _Lists | None = None
    ) -> list[ToolProfile]:
        """Return the named lists, less any that is unknown or gives nothing."""
        lists = self._lists if lists is None else lists
        found = [lists.get(name) for name in names]
        return [profile for profile in found if profile and _gives(profile)]

    def _admits(
        self,
        profile: ToolProfile,
        name: str,
        servers: Mapping[str, str] | None = None,
    ) -> bool:
        """Whether a list offers ``name``, by the servers known now or by others."""
        servers = self._servers if servers is None else servers
        return group_admits(name, profile.allow, profile.deny, servers)


def _gives(profile: ToolProfile) -> bool:
    """Whether a list gives a chat anything: tools, or permissions alone."""
    return not profile.for_subagents
