"""The rules behind the Permission groups page: its order, saves, renames, deletes.

A permission group is a built-in tool list, a package's, or an entry of config.yaml's
``tool_profiles``. The page reads the file each time, so an entry broken by hand shows
with its reason. A save writes the file, then applies its groups to the running chief.
``color`` and ``tool_list_order`` are only for showing: nothing that decides what a
chat is offered reads them.
"""

import logging
from collections.abc import Callable, Mapping, Sequence
from dataclasses import asdict, dataclass, field, replace
from functools import partial
from pathlib import Path
from typing import Any

import yaml

from chief.agent.tool_sets import POWERFUL, ToolSets
from chief.config import ConfigError, ToolProfile, edit_tool_profiles, load_raw
from chief.config.coerce import READONLY, mapping, tool_profile
from chief.config.schema import FULL, TEXTING
from chief.persistence.session_files import LOCKED_TOOLS, SessionFiles
from chief.subagents import AgentRegistry
from chief.tools.registry import matches

logger = logging.getLogger(__name__)

#: What an entry's ``color`` may be; the values are in ``static/chat.css``.
COLORS = ("ink", "purple", "blue", "teal", "green", "gold", "rust", "berry")
#: Where the shipped groups start, from most to least permissions.
STARTING_ORDER = ("full", "developer", "file-ops", "memory", "basic", "texting")
_NAME_MAX = 40
# How many powerful tools a group offers, then how many tools.
_Weight = tuple[int, int]


class GroupError(ValueError):
    """Why a change to a group was refused, in words for the owner."""


def starting_place(
    order: Sequence[str], weights: Mapping[str, _Weight], new: _Weight
) -> int:
    """Return where a new group goes: above the first one with fewer tools.

    Powerful tools count first; between groups with as many, all tools do.

    Args:
        order: The groups from top to bottom.
        weights: Each one's (powerful tools, all tools).
        new: The new group's.
    """
    lower = (at for at, name in enumerate(order) if weights[name] < new)
    return next(lower, len(order))


def ordered(
    saved: object, names: Sequence[str], weights: Mapping[str, _Weight]
) -> list[str]:
    """Return every group from top to bottom.

    Args:
        saved: The file's ``tool_list_order``, whatever it holds.
        names: The groups there are.
        weights: Each one's (powerful tools, all tools).

    Returns:
        The saved names that exist, with each group they leave out at its
        starting place.
    """
    listed = saved if isinstance(saved, list) else []
    order = list(dict.fromkeys(name for name in listed if name in names))
    for at, name in reversed([*enumerate(STARTING_ORDER)]):
        if name in names and name not in order:
            below = [n for n in STARTING_ORDER[at + 1 :] if n in order]
            order.insert(order.index(below[0]) if below else len(order), name)
    for name in names:
        if name not in order:
            order.insert(starting_place(order, weights, weights[name]), name)
    return order


def _without(lists: Mapping[str, ToolProfile], gone: str) -> dict[str, ToolProfile]:
    """The groups a chat can be on, but for one that is to go."""
    return {n: p for n, p in lists.items() if n != gone and p.allow}


@dataclass
class _Disk:
    """config.yaml's groups as the file has them now.

    Attributes:
        profiles: The entries that can be used.
        colors: Every entry's color, one of ``COLORS``.
        broken: Why each other entry can't be used.
        order: The raw ``tool_list_order``.
        problem: Why the file could not be read at all, or None.
    """

    profiles: dict[str, ToolProfile] = field(default_factory=dict)
    colors: dict[str, str] = field(default_factory=dict)
    broken: dict[str, str] = field(default_factory=dict)
    order: object = None
    problem: str | None = None


class PermissionGroups:
    """Reads and changes the permission groups; see the module docstring.

    No method awaits, so no turn runs in the middle of a change.
    """

    def __init__(
        self,
        tool_sets: ToolSets,
        files: SessionFiles,
        agents: AgentRegistry,
        tool_names: Callable[[], list[str]],
        tool_servers: Mapping[str, str],
        config_path: Path = Path("config.yaml"),
    ) -> None:
        """Bind the page to what holds and uses the groups.

        Args:
            tool_sets: The groups as chief runs them now.
            files: Each chat's settings, which name its groups.
            agents: The subagent files, which may name one.
            tool_names: Every registered tool's name.
            tool_servers: The MCP server each MCP tool belongs to, by tool name.
            config_path: The file the owner's groups are saved in.
        """
        self._sets = tool_sets
        self._files = files
        self._agents = agents
        self._tool_names = tool_names
        self._servers = tool_servers
        self._path = config_path

    def read(self, chats: Mapping[str, bool]) -> dict[str, Any]:
        """Return the page: every group from top to bottom, and every tool.

        Args:
            chats: Each chat there is, and whether it has other people in it.
        """
        disk = self._disk()
        lists = self._lists(disk)
        used: dict[str, list[str]] = {}
        for thread, other_people in chats.items():
            if self._files.tools(thread) is LOCKED_TOOLS:
                continue  # its setting can't be read, so it uses none
            chosen = self._sets.chosen(thread, other_people=other_people)
            for name in dict.fromkeys(chosen):
                used.setdefault(name, []).append(thread)
        notices = [disk.problem] if disk.problem else []
        if not disk.problem and not disk.broken and lists != self._sets.lists:
            notices.append(
                "config.yaml was changed by hand. What it says now applies at the "
                "next save here, or when chief restarts."
            )
        tools = self._tool_names()
        entries = {e for p in lists.values() for e in (*p.allow, *p.deny)}
        by_hand = {e for e in entries - {*tools} if not e.startswith("server:")}
        return {
            "groups": [
                self._group(name, disk, lists, used.get(name, []))
                for name in self._order(disk)
            ],
            "tools": [
                {
                    "name": name,
                    "server": self._servers.get(name),
                    "powerful": name in POWERFUL,
                }
                for name in tools
            ],
            # What each entry that is no tool's name admits, so the page needs no globs.
            "patterns": {
                entry: [name for name in tools if matches(name, (entry,))]
                for entry in sorted(by_hand)
            },
            "colors": list(COLORS),
            "notices": notices,
        }

    def place(self, allow: list[str], deny: list[str]) -> str | None:
        """Name the group a new one would start above, or None for the bottom.

        Args:
            allow: The new group's tools, globs and ``server:<name>`` entries.
            deny: What it leaves out of those.
        """
        disk = self._disk()
        order = self._order(disk)
        new = self._weight(ToolProfile(tuple(allow), tuple(deny)))
        at = starting_place(order, self._weights(disk), new)
        return order[at] if at < len(order) else None

    def save(
        self,
        name: str,
        *,
        was: str,
        before: Mapping[str, object] | None,
        allow: list[str],
        deny: list[str],
        color: str,
        others: Sequence[str],
        agreed: str,
    ) -> str | None:
        """Make, change or rename a group. Its ``permissions`` stay as they are.

        Args:
            name: What it is to be called.
            was: Its name now; "" makes a new one.
            before: The ``allow``, ``deny`` and ``permissions`` the page showed for
                ``was``.
            allow: Its tools, globs and ``server:<name>`` entries.
            deny: What it leaves out of those.
            color: One of ``COLORS``.
            others: The chats with other people in them.
            agreed: The question the owner said yes to, "" for none yet; one that
                reads differently now is asked again.

        Returns:
            A question to put to the owner first, with nothing saved; None once
            it is saved.

        Raises:
            GroupError: It can't be saved, and nothing changed.
        """
        disk = self._disk()
        name = " ".join(name.split())
        current = self._current(was, before, disk) if was else None
        if was and name != was and was in self._shipped:
            raise GroupError(f"{was} comes with chief, so it can't be renamed.")
        if not was or name != was:
            self._check_name(name, was, disk)
        if color not in COLORS:
            raise GroupError(f"The color must be one of {', '.join(COLORS)}.")
        # Without an allow, a chat can't use it and a subagent gets every tool.
        if not allow and (current is None or current.allow):
            raise GroupError("Pick at least one tool.")
        spec: dict[str, Any] = {"allow": allow, "deny": deny}
        try:
            profile = tool_profile(name, spec)
        except ConfigError as error:
            raise GroupError(str(error)) from error
        if current:
            profile = replace(profile, permissions=current.permissions)
        lists = {**self._lists(disk), name: profile}
        order = self._order(disk)
        if was:
            order[order.index(was)] = name
        else:
            weights = self._weights(disk)
            order.insert(starting_place(order, weights, self._weight(profile)), name)
        renamed = bool(was) and name != was
        if renamed:
            lists.pop(was, None)
        moves = self._moves(was, name, None) if renamed else {}
        self._check_files(None if renamed else lists)
        if question := self._question(moves, lists, others, agreed):
            return question
        spec["color"] = None if color == COLORS[0] else color
        if renamed:
            self._replace(was, {name: spec}, moves, name, order, disk)
        else:
            self._write({name: spec}, order, disk)
            self._sets.set_profiles(self._disk().profiles)
        return None

    def delete(
        self,
        name: str,
        replacement: str | None,
        *,
        others: Sequence[str],
        agreed: str,
    ) -> str | None:
        """Delete a group, giving what has no other one a replacement.

        A broken entry over a shipped group, or named ``readonly``, only goes: what
        comes with chief by that name is back, and who names it keeps it.

        Args:
            name: The group.
            replacement: The group for each chat it is the only one of, and for
                each subagent; None when there is no such chat or subagent.
            others: The chats with other people in them.
            agreed: The question the owner said yes to, "" for none yet; one that
                reads differently now is asked again.

        Returns:
            As for :meth:`save`.

        Raises:
            GroupError: It can't be deleted, and nothing changed.
        """
        disk = self._disk()
        self._known(name, disk)
        order = self._order(disk)
        if self._comes_with_chief(name):
            if name not in disk.broken:
                raise GroupError(f"{name} comes with chief, so it can't be deleted.")
            back = self._lists(disk)  # without the entry, so with the shipped group
            self._check_files(back)
            if question := self._question({}, back, others, agreed):
                return question
            self._write({name: None}, order, disk)
            self._sets.set_profiles(self._disk().profiles)
            return None
        lists = _without(self._lists(disk), name)
        if replacement and replacement not in lists:
            raise GroupError(f"Pick another group to take the place of {name}.")
        if not replacement and (stranded := self._stranded(name, lists)):
            # One a line, where the page puts each chat's name beside its key.
            raise GroupError(
                f"{name} is the only group of these. Pick a group to take its place:\n"
                + "\n".join(stranded)
            )
        self._check_files()
        moves = self._moves(name, replacement, lists)
        if question := self._question(moves, lists, others, agreed):
            return question
        order.remove(name)
        self._replace(name, {}, moves, replacement or "", order, disk)
        return None

    def reorder(self, names: list[str]) -> None:
        """Save the order the groups are shown in.

        Args:
            names: Every group, from top to bottom.

        Raises:
            GroupError: The names are not the groups there are, or the file
                can't be written.
        """
        disk = self._disk()
        if sorted(names) != sorted(self._order(disk)):
            raise GroupError("The groups changed meanwhile. Open the page again.")
        self._write({}, names, disk)

    @property
    def _shipped(self) -> Mapping[str, ToolProfile]:
        """The groups that come with chief or a package."""
        return self._sets.with_profiles({})

    def _comes_with_chief(self, name: str) -> bool:
        """Whether a name means something with no entry in the file."""
        return name == READONLY or name in self._shipped

    def _disk(self) -> _Disk:
        """Read config.yaml's groups, one entry at a time."""
        disk = _Disk()
        try:
            raw = load_raw(self._path)
            entries = mapping(raw.get("tool_profiles"), "tool_profiles")
        except (ConfigError, yaml.YAMLError, OSError, UnicodeDecodeError) as error:
            disk.problem = f"config.yaml can't be read, so nothing can change: {error}"
            return disk
        disk.order = raw.get("tool_list_order")
        for key, spec in entries.items():
            name = str(key)
            color = spec.get("color") if isinstance(spec, dict) else None
            disk.colors[name] = color if color in COLORS else COLORS[0]
            try:
                disk.profiles[name] = tool_profile(name, spec)
            except ConfigError as error:
                disk.broken[name] = str(error)
        return disk

    def _lists(self, disk: _Disk) -> Mapping[str, ToolProfile]:
        """Every group that can be used, as the file has them."""
        if disk.problem:
            return self._sets.lists
        return self._sets.with_profiles(disk.profiles)

    def _order(self, disk: _Disk) -> list[str]:
        """Every group from top to bottom, broken ones too."""
        weights = self._weights(disk)
        return ordered(disk.order, list(weights), weights)

    def _weights(self, disk: _Disk) -> dict[str, _Weight]:
        """Each group's (powerful tools, all tools); a broken one weighs nothing."""
        lists = self._lists(disk)
        weights = {name: self._weight(profile) for name, profile in lists.items()}
        return {**weights, **{name: (0, 0) for name in disk.broken}}

    def _weight(self, profile: ToolProfile) -> _Weight:
        allow = profile.allow or ("*",)  # as a subagent takes it
        offered = [
            name
            for name in self._tool_names()
            if matches(name, allow, self._servers)
            and not matches(name, profile.deny, self._servers)
        ]
        return len(POWERFUL.intersection(offered)), len(offered)

    def _group(
        self,
        name: str,
        disk: _Disk,
        lists: Mapping[str, ToolProfile],
        chats: list[str],
    ) -> dict[str, Any]:
        problem = disk.broken.get(name)
        profile = ToolProfile() if problem else lists[name]
        return {
            "name": name,
            "color": disk.colors.get(name, COLORS[0]),
            "allow": list(profile.allow),
            "deny": list(profile.deny),
            "permissions": asdict(profile.permissions),
            "shipped": self._comes_with_chief(name),
            "editable": name != FULL and not problem and not disk.problem,
            "problem": problem,
            "chats": chats,
            "agents": list(self._agents.using(name).values()),
            "stranded": self._stranded(name, _without(lists, name)),
        }

    def _known(self, name: str, disk: _Disk) -> None:
        """Refuse a name no group has, or any while the file can't be read."""
        if disk.problem:
            raise GroupError(disk.problem)
        if name not in self._weights(disk):
            raise GroupError(f"There is no group named {name}. Open the page again.")

    def _current(
        self, was: str, before: Mapping[str, object] | None, disk: _Disk
    ) -> ToolProfile:
        """Return the group being changed, if it is still as the page showed it."""
        self._known(was, disk)
        if was == FULL:
            raise GroupError("full is every tool, so it can't be changed.")
        if problem := disk.broken.get(was):
            raise GroupError(f"{problem}. Fix it in config.yaml, or delete it.")
        current = self._lists(disk)[was]
        now = {
            "allow": list(current.allow),
            "deny": list(current.deny),
            "permissions": asdict(current.permissions),
        }
        if before != now:
            raise GroupError(
                f"{was} changed since this page showed it. Open it again, so that "
                "nothing added meanwhile is lost."
            )
        return current

    def _check_name(self, name: str, was: str, disk: _Disk) -> None:
        """Refuse a new name that is empty, odd or taken."""
        if not name:
            raise GroupError("Give the group a name.")
        if len(name) > _NAME_MAX:
            raise GroupError(f"The name can have at most {_NAME_MAX} characters.")
        if not name.isprintable():
            raise GroupError("The name has characters that can't be seen.")
        if disk.problem:
            raise GroupError(disk.problem)
        for taken in (READONLY, *self._weights(disk)):
            if taken != was and taken.casefold() == name.casefold():
                raise GroupError(f"There is already a group named {taken}.")

    def _moves(
        self, old: str, new: str | None, left: Mapping[str, ToolProfile] | None
    ) -> dict[str, list[str]]:
        """The groups each chat naming ``old`` has once it is renamed or deleted.

        Args:
            old: The group's name now.
            new: Its new name, or the group that replaces it.
            left: On a delete, the groups there still are: a chat that has one of
                them does without ``new``. None on a rename.
        """
        moved = {}
        for thread, names in self._files.naming(old).items():
            replace = left is None or not any(name in left for name in names)
            kept = [new if name == old and replace else name for name in names]
            moved[thread] = [
                name for name in dict.fromkeys(kept) if name and name != old
            ]
        return moved

    def _stranded(self, name: str, left: Mapping[str, ToolProfile]) -> list[str]:
        """Name each chat and subagent that would have none of the groups ``left``."""
        chats = [
            thread
            for thread, names in self._moves(name, None, left).items()
            if not any(n in left for n in names)
        ]
        return chats + [f"subagent {a}" for a in self._agents.using(name).values()]

    def _check_files(self, lists: Mapping[str, ToolProfile] | None = None) -> None:
        """Refuse a change that could pass by a chat whose groups can't be told.

        Args:
            lists: The groups as the change leaves them, which may go on when none
                gives more; None for a rename or delete, which every chat must follow.
        """
        unread = self._files.unread()
        if unread and (lists is None or self._sets.widened(lists, self._tool_names())):
            raise GroupError(
                "A chat's Settings.yaml can't be used, so chief can't tell what this "
                "would change there. Fix it first, for:\n" + "\n".join(unread)
            )

    def _question(
        self,
        moves: Mapping[str, list[str]],
        lists: Mapping[str, ToolProfile],
        others: Sequence[str],
        agreed: str,
    ) -> str | None:
        """Ask about each chat whose other people could newly steer or read more.

        A chat made later starts on the default group, so it is asked about too. None
        when there is no such chat, or ``agreed`` is this very question.
        """
        lines = []
        for thread in (*others, None):
            if thread is None:
                names = [TEXTING]
            else:
                names = moves.get(thread) or self._sets.chosen(
                    thread, other_people=True
                )
            words = self._sets.newly_steerable(thread, names, lists, self._tool_names())
            if words:
                who = thread or "New chats with other people"
                lines.append(f"{who}: {', '.join(words)}")
        question = "\n".join(["Other people in these chats could newly steer:", *lines])
        return question if lines and question != agreed else None

    def _write(
        self,
        entries: Mapping[str, Mapping[str, Any] | None],
        order: Sequence[str],
        disk: _Disk,
        *,
        copied: str | None = None,
    ) -> None:
        """Write entries and the whole order, keeping saved names not known now.

        A new entry starts as ``copied`` is in the file, if one is named.
        """
        kept = list(order)
        known = {*self._weights(disk), *entries}
        saved = disk.order if isinstance(disk.order, list) else []
        for at, name in enumerate(saved):
            if isinstance(name, str) and name not in known:
                above = [n for n in saved[:at] if n in kept]
                kept.insert(kept.index(above[-1]) + 1 if above else 0, name)
        try:
            edit_tool_profiles(entries, kept, self._path, copied=copied)
        except (ConfigError, OSError) as error:
            raise GroupError(f"Not saved: {error}") from error

    def _replace(
        self,
        old: str,
        new: Mapping[str, Mapping[str, Any]],
        moves: Mapping[str, list[str]],
        agents_get: str,
        order: Sequence[str],
        disk: _Disk,
    ) -> None:
        """Move a group's chats and subagents, then drop it; all of it or nothing.

        A crash part-way leaves the old entry and the new one, so no chat or
        subagent ever names a group that is gone.
        """
        lists, shown = dict(self._sets.lists), self._order(disk)
        undo: list[Callable[[], None]] = []
        try:
            if new:
                self._write(new, shown, disk, copied=old)
                undo.append(
                    partial(self._write, dict.fromkeys(new), shown, disk),
                )
                self._sets.set_profiles(self._disk().profiles)
            for thread, names in moves.items():
                had = self._files.naming(old)[thread]
                self._files.set_tools_list(thread, names)
                undo.append(partial(self._files.set_tools_list, thread, had))
            for path in self._agents.using(old):
                self._agents.set_profile(path, agents_get)
                undo.append(partial(self._agents.set_profile, path, old))
            self._write({old: None}, order, disk)
        except (GroupError, OSError) as error:
            for step in reversed(undo):
                try:
                    step()
                except (GroupError, OSError):
                    logger.exception("could not undo a change of group %s", old)
            self._sets.set_profiles(lists)
            raise GroupError(f"Nothing was changed: {error}") from error
        self._sets.set_profiles(self._disk().profiles)
