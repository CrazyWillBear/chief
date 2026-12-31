"""Which tools a session is offered, from its Settings.yaml ``tools`` block.

``set`` names a permission group (called a list here), or several (a built-in one, or
one of config's ``tool_profiles``), which add up: a tool is offered if any of them
admits it, and a list's ``deny`` counts only inside that list. An entry is a tool name,
a glob, or ``server:<name>`` for one MCP server's tools. ``on`` adds extra names on top
of the lists, and ``off`` takes names away whatever the lists say, each marked with the
session that took it. A chat that names no list takes ``full``, or ``texting`` if it has
other people (anyone but the owner) in it. A list that is unknown, or gives neither a
tool nor a permission, is skipped and the owner told once. The owner's own chat always
keeps the reporting tools. With no list left it is offered those and its ``on`` tools,
with a bad block those alone; a chat with other people is then offered nothing. Only the
owner picks a chat's lists, so they may offer it anything; ``steer_words`` says what the
panel warns about. The block is read live, so an edit applies to the next model call,
and so does a change to the groups (``set_profiles``).
"""

import re
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import replace
from typing import Any, Final

from chief.agent.reply_reminder import GROUP_CHAT
from chief.config.schema import FULL, TEXTING, ToolProfile
from chief.gate_rules import EXA_SERVER
from chief.permissions import Permissions, defaults, widest
from chief.persistence.session_files import LOCKED_TOOLS, SessionFiles
from chief.recipients import REPLY
from chief.skills import LOAD_SKILL
from chief.tools.registry import group_admits, matches

# The squad tools' names. They live here, not in squads, because agent cannot
# import squads; squads imports them from here.
FINISH = "finish"
SQUAD_TASK = "squad_task"
SEND_MSG = "send_msg"

# Tools an owner's session always keeps: reporting back, and talking to the owner or
# a peer. Taking one away would leave a session unable to report.
REPORTING_TOOLS = frozenset({FINISH, SQUAD_TASK, GROUP_CHAT, SEND_MSG})

_EXA = f"server:{EXA_SERVER}"
# Every tool but these lets the people in a chat steer the owner's machine, chats or
# squads, so the panel warns about it: another MCP tool or one added later too.
_NOT_STEERABLE = (REPLY, SEND_MSG, _EXA)
# The tools that change the machine, chief or other chats; the Permission groups page
# sets them apart, and orders the groups by how many of them each offers.
POWERFUL = frozenset(
    {
        "shell",
        "spawn_agent",
        "write_file",
        "edit_file",
        "session",
        "squad",
        "schedule",
        "monitor",
        "switch_model",
        "restart",
        "rollback",
        "update",
    }
)
# A chat's ``tools`` block, None when it has none.
_Block = Mapping[str, object] | None
_Lists = Mapping[str, ToolProfile]
# What the panel warns with, for the tools with words of their own.
_STEERS = {
    "shell": "terminal commands, which reach past this chat",
    "write_file": "writing files",
    "edit_file": "writing files",
    "read_file": "reading files",
    "session": "managing your chats",
    "squad": "running squads",
    FINISH: "squad reports",
    SQUAD_TASK: "squad reports",
    GROUP_CHAT: "group chats",
    LOAD_SKILL: "reading your skills",
}
STEERS_OTHER = "running actions on this machine or in your chats"
READS_ALL_CHATS = "reading all your chats"
#: The value of each permission that lets a chat's people steer more, in words.
PERMISSION_WORDS: Final = {
    "chats": ("all", READS_ALL_CHATS),
    "internet": ("yes", "using the internet from the terminal without asking"),
    "files": (
        "any",
        "reading every file chief can, other chats' settings included",
    ),
}

_BASIC = (
    _EXA,
    LOAD_SKILL,
    "text_owner",
    "withdraw_approval",
    *sorted(REPORTING_TOOLS),
)
_FILE_OPS = ("read_file", "write_file", "edit_file")
# The built-in lists. config's tool_profiles may redefine any (config/coerce.py).
BUILT_IN_LISTS = {
    TEXTING: ToolProfile(allow=(REPLY, _EXA, SEND_MSG)),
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


def steer_words(tool: str, servers: Mapping[str, str] | None = None) -> str | None:
    """Say what a tool lets a chat's people steer, None for one that is safe.

    Args:
        tool: The tool's name, or a list's ``server:<name>`` entry.
        servers: Each MCP tool's server name.
    """
    if matches(tool, _NOT_STEERABLE, servers):
        return None
    return _STEERS.get(tool, STEERS_OTHER)


class ToolSets:
    """Answers which tools a session is offered now; see the module docstring."""

    def __init__(
        self,
        files: SessionFiles,
        profiles: Mapping[str, ToolProfile] | None = None,
        servers: Mapping[str, str] | None = None,
        package_lists: Mapping[str, ToolProfile] | None = None,
    ) -> None:
        """Create the answerer over a chat's settings.

        Args:
            files: The per-chat settings store the ``tools`` block lives in.
            profiles: The configured ``tool_profiles``; the built-in lists are
                kept under names they do not redefine.
            servers: Each MCP tool's server name (live), for ``server:`` entries.
            package_lists: The lists packages registered; one named like a
                built-in or configured list is not used.
        """
        self._files = files
        self._servers = {} if servers is None else servers
        self._shipped = {**(package_lists or {}), **BUILT_IN_LISTS}
        self._lists = {**self._shipped, **(profiles or {})}
        # The (session, list) pairs the owner has been told are skipped.
        self._told: set[tuple[str, str]] = set()

    @property
    def full_is_everything(self) -> bool:
        """Whether ``full`` leaves no tool out, as chief ships it."""
        full = self._lists[FULL]
        return "*" in full.allow and not full.deny

    def full_offers(self, name: str) -> bool:
        """Tell whether ``full`` has a tool.

        Args:
            name: The tool's name.
        """
        return self._admits(self._lists[FULL], name)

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
        return self._listed(
            thread_key, name, other_people=other_people
        ) and name not in self.off(thread_key)

    def _listed(self, thread_key: str, name: str, *, other_people: bool) -> bool:
        """Whether a session's lists and ``on`` offer a tool, whatever is off."""
        self._tell_skipped(thread_key, other_people=other_people)
        return self._block_lists(
            self._files.tools(thread_key), name, other_people=other_people
        )

    def _block_lists(
        self,
        block: _Block,
        name: str,
        *,
        other_people: bool,
        lists: _Lists | None = None,
    ) -> bool:
        """Whether a ``tools`` block's lists and ``on`` offer a tool."""
        if block is LOCKED_TOOLS:
            return False
        profiles = self._usable(_set_names(block, other_people=other_people), lists)
        if other_people and not profiles:
            return False
        return name in _on(block) or any(self._admits(p, name) for p in profiles)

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
        self, block: _Block, *, other_people: bool, lists: _Lists | None = None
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
        self, block: _Block, target: str, tool_names: list[str], *, other_people: bool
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
        taken = _off(block)
        lists = self._profiles(self._files.tools(target), other_people=other_people)
        known = {*tool_names, *taken}
        if any(
            _open_gains(profile, lists, known, str)
            for profile in self._profiles(block, other_people=other_people)
        ):
            return True
        return any(
            name not in taken
            and self._block_lists(block, name, other_people=other_people)
            and not always_offered(name, other_people=other_people)
            and not self._listed(target, name, other_people=other_people)
            for name in (*tool_names, *_patterns(self._lists.values()), *_on(block))
        )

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
        words = self._gains(block, after, lists, tool_names)
        # Asked of a cut-off squad member too: once it leaves, nothing asks again.
        for name in () if thread_key is None else self._own(thread_key):
            words.pop(PERMISSION_WORDS[name][1], None)
        return list(words)

    def widened(
        self, lists: Mapping[str, ToolProfile], tool_names: list[str]
    ) -> list[str]:
        """Name the lists that would let the people of a chat on them steer more.

        Args:
            lists: Every list by name, as the change would leave them.
            tool_names: Every registered tool's name.
        """
        blocks = {name: {"set": name} for name in lists}
        return [
            name
            for name, block in blocks.items()
            if self._gains(block, block, lists, tool_names)
        ]

    def _gains(
        self, before: _Block, after: _Block, lists: _Lists, tool_names: list[str]
    ) -> dict[str, None]:
        """What a block offers with ``lists`` that the one before does not now.

        In words, each once and in order.
        """
        listed = [*self._lists.values(), *lists.values()]
        candidates = (*tool_names, *_patterns(listed))
        words = [
            steer_words(name, self._servers)
            for name in candidates
            if name not in _off(before)
            and self._block_lists(after, name, other_people=True, lists=lists)
            and not self._block_lists(before, name, other_people=True)
        ]
        held = self._profiles(before, other_people=True)
        offered = self._profiles(after, other_people=True, lists=lists)
        known = {*tool_names, *_off(before)}
        words += [
            word for p in offered for word in _open_gains(p, held, known, steer_words)
        ]
        given = self.given(after, other_people=True, lists=lists)
        words += permission_words(given, self.given(before, other_people=True))
        return dict.fromkeys(filter(None, words))

    def steerable(self, names: list[str]) -> list[str]:
        """Say in words what lists together would let a chat's people steer."""
        words: list[str | None] = []
        for profile in self._usable(names):
            globbed = _has_glob(profile.allow)
            tools = _STEERS if globbed else profile.allow
            words += [
                steer_words(tool) for tool in tools if self._admits(profile, tool)
            ]
            if globbed:
                # A pattern also offers tools that are not registered yet.
                words.append(STEERS_OTHER)
            words += permission_words(profile.permissions)
        return list(dict.fromkeys(filter(None, words)))

    def chosen(self, thread_key: str, *, other_people: bool) -> list[str]:
        """Return the list names a session is offered from.

        Args:
            thread_key: The session.
            other_people: Whether the session's chat reaches anyone but the owner;
                with no list named, such a chat takes ``texting``, another ``full``.
        """
        return _set_names(self._files.tools(thread_key), other_people=other_people)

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
        if other is None or _open_gains(other, held, set(), str):
            return False
        candidates = {*self._servers, *_patterns([*held, other])}
        return not any(
            self._admits(other, name) and not any(self._admits(p, name) for p in held)
            for name in candidates
        )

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

    def off(self, thread_key: str) -> dict[str, str]:
        """Return the tools taken from a session, each with who took it.

        Args:
            thread_key: The session.
        """
        return _off(self._files.tools(thread_key))

    def set_off(self, thread_key: str, off: dict[str, str]) -> None:
        """Replace the tools taken from a session; {} gives every tool back.

        Args:
            thread_key: The session.
            off: Tool name to the session that took it.

        Raises:
            OSError: The session's ``tools`` block is bad, or the write failed.
        """
        self._files.set_tools_off(thread_key, off)

    def set_list(self, thread_key: str, names: list[str]) -> None:
        """Choose the lists a session is offered from.

        [] leaves none, and drops the tools added on top of them.

        Args:
            thread_key: The session.
            names: The list names; the owner's panel passes one.

        Raises:
            OSError: The session's ``tools`` block is bad, or the write failed.
        """
        self._files.set_tools_list(thread_key, names)

    def _profiles(
        self, block: _Block, *, other_people: bool, lists: _Lists | None = None
    ) -> list[ToolProfile]:
        """Return the lists a ``tools`` block offers from; none for a bad block."""
        if block is LOCKED_TOOLS:
            return []
        return self._usable(_set_names(block, other_people=other_people), lists)

    def _usable(
        self, names: Sequence[str], lists: _Lists | None = None
    ) -> list[ToolProfile]:
        """Return the named lists, less any that is unknown or gives nothing."""
        lists = self._lists if lists is None else lists
        found = [lists.get(name) for name in names]
        return [profile for profile in found if profile and _gives(profile)]

    def _admits(self, profile: ToolProfile, name: str) -> bool:
        """Whether a list offers ``name``."""
        return group_admits(name, profile.allow, profile.deny, self._servers)


def _gives(profile: ToolProfile) -> bool:
    """Whether a list gives a chat anything: tools, or permissions alone."""
    return not profile.for_subagents


def permission_words(
    permissions: Permissions, before: Permissions | None = None
) -> list[str]:
    """Say what permissions would let a chat's people steer that they can't now.

    Args:
        permissions: What the chat would have.
        before: What it has; None for what any chat with other people has.
    """
    had = (before or defaults(other_people=True)).entries()
    return [
        words
        for name, (wide, words) in PERMISSION_WORDS.items()
        if permissions.entries().get(name) == wide != had.get(name)
    ]


def _set_names(block: _Block, *, other_people: bool) -> list[str]:
    """The list names a ``tools`` block picks, or the default one."""
    if block is None or "set" not in block:
        return [TEXTING if other_people else FULL]
    value = block["set"]
    return [str(name) for name in value] if isinstance(value, list) else [str(value)]


def _patterns(lists: Iterable[ToolProfile]) -> list[str]:
    """Every list's entries: they stand for tools no server registers now but may."""
    entries = [(*profile.allow, *profile.deny) for profile in lists]
    return ["*", *(pattern for entry in entries for pattern in entry)]


def _on(block: _Block) -> list[str]:
    """The tool names a ``tools`` block adds to its lists."""
    on = (block or {}).get("on")
    return list(on) if isinstance(on, list) else []


def _off(block: _Block) -> dict[str, str]:
    """The tools a ``tools`` block takes away, each with who took it."""
    off = (block or {}).get("off")
    return dict(off) if isinstance(off, dict) else {}


def _open_gains(
    offered: ToolProfile,
    held: list[ToolProfile],
    known: set[str],
    say: Callable[[str], str | None],
) -> list[str]:
    """What a list offers beyond the lists held, of the tools not registered now.

    That is its globs, its ``server:`` entries, and a server's tools it names. When in
    doubt it counts, as one held list must cover an entry alone.

    Args:
        offered: The list.
        held: The lists the chat has now.
        known: Tools that are registered or switched off, which are compared by name.
        say: Puts an entry in words; None for one that does not matter.
    """
    words: list[str] = []
    for entry in offered.allow:
        if entry in known or say(entry) is None:
            continue
        gains: list[list[str]] = [
            [
                word
                for deny in profile.deny
                if _leaves_out(deny, entry, profile, offered)
                and deny not in known
                and (word := say(deny))
            ]
            for profile in held
            if _within(entry, profile.allow)
        ]
        # A tool's own name that no list held lets in is compared already.
        uncovered = [say(entry) or ""] if _is_open(entry) else []
        least = min(gains, key=len, default=uncovered)
        words += least
    return words


def _leaves_out(deny: str, entry: str, held: ToolProfile, offered: ToolProfile) -> bool:
    """Whether a held list's ``deny`` may take out later tools that ``entry`` offers."""
    named = not _is_open(entry)
    if deny.startswith("server:"):
        # A server's tools are named after it, up to the first wildcard here.
        start = f"mcp_{deny.removeprefix('server:')}_"
        text = re.split(r"[*?[]", entry)[0]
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
    return entry.startswith("server:") or _has_glob((entry,))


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


def _has_glob(patterns: tuple[str, ...]) -> bool:
    """Whether any pattern is more than one tool's name."""
    return any(char in pattern for pattern in patterns for char in "*?[")
