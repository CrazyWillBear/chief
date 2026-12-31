"""The rules behind the Permission groups page: its order, saves, renames, deletes.

A permission group is a built-in tool list, a package's, or an entry of config.yaml's
``tool_profiles``. The page reads the file each time, so an entry broken by hand shows
with its reason. A save writes the file, then applies its groups to the running chief,
and the default groups for new squad members (``new_member_groups``) with them.
``color`` and ``tool_list_order`` are only for showing: nothing that decides what a
chat is offered reads them.
"""

import logging
from collections.abc import Callable, Mapping, Sequence
from dataclasses import asdict, replace
from functools import partial
from pathlib import Path
from typing import Any

from chief.agent.steering import POWERFUL
from chief.agent.tool_sets import ToolSets
from chief.config import ConfigError, ToolProfile, edit_tool_profiles
from chief.config.coerce import READONLY, tool_profile
from chief.config.schema import FULL, TEXTING
from chief.permissions import Permissions, read_permissions
from chief.persistence.session_files import LOCKED_TOOLS, SessionFiles
from chief.subagents import AgentRegistry
from chief.subagents.pool import SubagentPool
from chief.tools.registry import group_admits, matches
from chief.web.group_file import COLORS, GroupsFile, read_groups
from chief.web.group_moves import (
    NO_SQUADS,
    Squads,
    SquadsFirstError,
    moved,
    moves_from,
    pickable,
    stranded,
    without,
)
from chief.web.group_order import Weight, group_choices, ordered, starting_place
from chief.web.group_questions import ONLINE, GroupQuestions, gives_net
from chief.web.new_members import default_groups, default_notices, moved_default

logger = logging.getLogger(__name__)

_NAME_MAX = 40


class GroupError(ValueError):
    """Why a change to a group was refused, in words for the owner."""


def _permissions(given: Mapping[str, object]) -> Permissions:
    """Read the permissions the page sent, each one of its choices or None."""
    block = {name: value for name, value in given.items() if value is not None}
    permissions, problem = read_permissions(block)
    if problem:
        raise GroupError(problem)
    return permissions


class PermissionGroups:
    """Reads and changes the permission groups; see the module docstring.

    No method awaits, so no turn runs in the middle of a change.
    """

    def __init__(
        self,
        tool_sets: ToolSets,
        files: SessionFiles,
        agents: AgentRegistry,
        runs: SubagentPool,
        tool_names: Callable[[], list[str]],
        tool_servers: Mapping[str, str],
        config_path: Path = Path("config.yaml"),
    ) -> None:
        """Bind the page to what holds and uses the groups.

        Args:
            tool_sets: The groups as chief runs them now.
            files: Each chat's settings, which name its groups.
            agents: The subagent files, which may name some.
            runs: The running subagents, which may have some.
            tool_names: Every registered tool's name.
            tool_servers: The MCP server each MCP tool belongs to, by tool name.
            config_path: The file the owner's groups are saved in.
        """
        self._sets = tool_sets
        self._files = files
        self._agents = agents
        self._runs = runs
        self._tool_names = tool_names
        self._servers = tool_servers
        self._path = config_path
        self._questions = GroupQuestions(tool_sets, files, tool_names)

    def read(
        self, chats: Mapping[str, bool], squads: Squads = NO_SQUADS
    ) -> dict[str, Any]:
        """Return the page: every group from top to bottom, and every tool.

        Args:
            chats: Each chat there is, and whether it has other people in it.
            squads: The groups each squad starts its new members on.
        """
        disk = read_groups(self._path)
        lists = self._lists(disk)
        used: dict[str, list[str]] = {}
        for thread, other_people in chats.items():
            if self._files.tools(thread) is LOCKED_TOOLS:
                continue  # its setting can't be read, so it uses none
            chosen = self._sets.chosen(thread, other_people=other_people)
            for name in dict.fromkeys(chosen):
                used.setdefault(name, []).append(thread)
        notices = [disk.problem] if disk.problem else []
        default, usable = self._new_members(disk), self._usable(disk)
        live = (self._sets.lists, self._sets.new_members)
        if not disk.problem and not disk.broken and (lists, default) != live:
            notices.append(
                "config.yaml was changed by hand. What it says now applies at the "
                "next save here, or when chief restarts."
            )
        notices += default_notices(disk, default, usable)
        tools = self._tool_names()
        entries = {e for p in lists.values() for e in (*p.allow, *p.deny)}
        by_hand = {e for e in entries - {*tools} if not e.startswith("server:")}
        return {
            "groups": [
                self._group(name, disk, lists, used.get(name, []), squads)
                for name in self._order(disk)
            ],
            "tools": [
                {
                    "name": name,
                    "server": self._servers.get(name),
                    "powerful": name in POWERFUL,
                    "opt_in": self._sets.is_opt_in(name),
                }
                for name in tools
            ],
            # What each entry that is no tool's name admits, so the page needs no globs.
            "patterns": {
                entry: [name for name in tools if matches(name, (entry,))]
                for entry in sorted(by_hand)
            },
            "new_members": group_choices(default, usable),
            "colors": list(COLORS),
            "notices": notices,
        }

    def place(self, allow: list[str], deny: list[str]) -> str | None:
        """Name the group a new one would start above, or None for the bottom.

        Args:
            allow: The new group's tools, globs and ``server:<name>`` entries.
            deny: What it leaves out of those.
        """
        disk = read_groups(self._path)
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
        permissions: Mapping[str, object] | None = None,
        squads: Squads = NO_SQUADS,
    ) -> str | None:
        """Make, change or rename a group.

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
            permissions: Each of ``permissions.CHOICES`` it is to have, None for one
                it is not to; None for all leaves them as they are.
            squads: As for :meth:`read`.

        Returns:
            A question to put to the owner first, with nothing saved; None once
            it is saved.

        Raises:
            GroupError: It can't be saved, and nothing changed.
            SquadsFirstError: It can be once these squads moved, and nothing changed.
        """
        disk = read_groups(self._path)
        name = " ".join(name.split())
        current = self._current(was, before, disk) if was else None
        if was and name != was and was in self._shipped:
            raise GroupError(f"{was} comes with chief, so it can't be renamed.")
        if not was or name != was:
            self._check_name(name, was, disk)
        if color not in COLORS:
            raise GroupError(f"The color must be one of {', '.join(COLORS)}.")
        held = current.permissions if current else Permissions()
        given = held if permissions is None else _permissions(permissions)
        # A group without an allow is made by hand (ToolProfile.subagent_allow).
        if not allow and current and current.for_subagents:
            if given != held:
                raise GroupError(
                    "This group is only for subagents, which get no permissions of "
                    "their own. Pick a tool to make it a group for chats."
                )
        elif not allow:
            if name in (TEXTING, FULL):
                raise GroupError(f"{name} needs at least one tool.")
            if not given.entries():
                raise GroupError("Pick at least one tool or permission.")
            deny = []  # with one, it would be a group for subagents
        spec: dict[str, Any] = {"allow": allow, "deny": deny}
        try:
            profile = tool_profile(name, spec)
        except ConfigError as error:
            raise GroupError(str(error)) from error
        profile = replace(profile, permissions=given)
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
        moves = moves_from(self._files.naming(was), was, name, None) if renamed else {}
        self._check_files(None if renamed else lists)
        online = [ONLINE] if gives_net(profile) and not gives_net(current) else []
        if question := self._questions.ask(moves, lists, others, agreed, online):
            return question
        spec["color"] = None if color == COLORS[0] else color
        # Also in the first entry over a shipped group, whose permissions it keeps.
        if given != held or was not in disk.profiles:
            spec["permissions"] = asdict(given)
        if renamed:
            if first := moves_from(squads, was, name, None):
                raise SquadsFirstError(first)
            default = moved_default(self._new_members(disk), was, name, None)
            self._replace(was, {name: spec}, moves, name, order, disk, default)
        else:
            self._write({name: spec}, order, disk)
            self._apply()
        return None

    def delete(
        self,
        name: str,
        replacement: str | None,
        *,
        others: Sequence[str],
        agreed: str,
        squads: Squads = NO_SQUADS,
    ) -> str | None:
        """Delete a group, giving what has no other one a replacement.

        An entry over a shipped group, or a broken one named ``readonly``, only goes:
        what comes with chief by that name is back, and who names it keeps it.

        Args:
            name: The group.
            replacement: The group for each chat and squad it is the only one of, for
                each subagent, and for the default for new squad members if it is the
                only one there; None when there is none of these.
            others: The chats with other people in them.
            agreed: The question the owner said yes to, "" for none yet; one that
                reads differently now is asked again.
            squads: As for :meth:`read`.

        Returns:
            As for :meth:`save`.

        Raises:
            GroupError: It can't be deleted, and nothing changed.
            SquadsFirstError: As for :meth:`save`.
        """
        disk = read_groups(self._path)
        self._known(name, disk)
        order = self._order(disk)
        if self._comes_with_chief(name):
            if name not in disk.broken and name not in disk.profiles:
                raise GroupError(f"{name} comes with chief, so it can't be deleted.")
            left = {n: p for n, p in disk.profiles.items() if n != name}
            back = self._sets.with_profiles(left)  # with the shipped group
            self._check_files(back)
            now = self._lists(disk).get(name)
            online = (
                [ONLINE] if gives_net(back.get(name)) and not gives_net(now) else []
            )
            if question := self._questions.ask({}, back, others, agreed, online):
                return question
            self._write({name: None}, order, disk)
            self._apply()
            return None
        lists = without(self._lists(disk), name)
        if replacement and replacement not in lists:
            raise GroupError(f"Pick another group to take the place of {name}.")
        if not replacement and (bare := self._stranded(name, lists, squads, disk)):
            # One a line, where the page puts each chat's name beside its key.
            raise GroupError(
                f"{name} is the only group of these. Pick a group to take its place:\n"
                + "\n".join(bare)
            )
        self._check_files()
        moves = moves_from(self._files.naming(name), name, replacement, lists)
        first = moves_from(squads, name, replacement, lists)
        default = moved_default(self._new_members(disk), name, replacement, lists)
        online = self._questions.newly_online(
            moves, first, default, squads, lists, others
        )
        if question := self._questions.ask(moves, lists, others, agreed, online):
            return question
        if first:
            raise SquadsFirstError(first)
        order.remove(name)
        self._replace(name, {}, moves, replacement or "", order, disk, default)
        return None

    def reorder(self, names: list[str]) -> None:
        """Save the order the groups are shown in.

        Args:
            names: Every group, from top to bottom.

        Raises:
            GroupError: The names are not the groups there are, or the file
                can't be written.
        """
        disk = read_groups(self._path)
        if sorted(names) != sorted(self._order(disk)):
            raise GroupError("The groups changed meanwhile. Open the page again.")
        self._write({}, names, disk)

    def set_new_members(self, names: Sequence[str]) -> None:
        """Save the default groups for new squad members, and use them at once.

        Members made before keep what they have.

        Args:
            names: The groups; a repeat is dropped.

        Raises:
            GroupError: None is given, one can't be used, or the file can't be
                written; nothing changed.
        """
        disk = read_groups(self._path)
        if disk.problem:
            raise GroupError(disk.problem)
        unique = list(dict.fromkeys(names))
        if not unique:
            raise GroupError("Pick at least one group. For every tool, pick full.")
        usable = self._usable(disk)
        if missing := [name for name in unique if name not in usable]:
            gone = ", ".join(missing)
            raise GroupError(
                f"New squad members can't start on {gone}: no such group can be used "
                f"now. Untick {gone}, then save again."
            )
        self._write({}, self._order(disk), disk, new_members=unique)
        self._sets.set_new_members(unique)

    @property
    def _shipped(self) -> Mapping[str, ToolProfile]:
        """The groups that come with chief or a package."""
        return self._sets.with_profiles({})

    def _comes_with_chief(self, name: str) -> bool:
        """Whether a name means something with no entry in the file."""
        return name == READONLY or name in self._shipped

    def _lists(self, disk: GroupsFile) -> Mapping[str, ToolProfile]:
        """Every group that can be used, as the file has them."""
        if disk.problem:
            return self._sets.lists
        return self._sets.with_profiles(disk.profiles)

    def _new_members(self, disk: GroupsFile) -> tuple[str, ...]:
        """The default for new squad members as the file has it, else as it runs."""
        return default_groups(disk, self._sets.new_members)

    def _usable(self, disk: GroupsFile) -> list[str]:
        """The groups a chat can be given now that the file keeps too, sorted."""
        return pickable(self._sets.list_names(), self._lists(disk))

    def _apply(self) -> None:
        """Take the groups and the default for new squad members from the file."""
        disk = read_groups(self._path)
        self._sets.set_profiles(disk.profiles)
        self._sets.set_new_members(self._new_members(disk))

    def _order(self, disk: GroupsFile) -> list[str]:
        """Every group from top to bottom, broken ones too."""
        weights = self._weights(disk)
        return ordered(disk.order, list(weights), weights)

    def _weights(self, disk: GroupsFile) -> dict[str, Weight]:
        """Each group's (powerful tools, all tools); a broken one weighs nothing."""
        lists = self._lists(disk)
        weights = {name: self._weight(profile) for name, profile in lists.items()}
        return {**weights, **{name: (0, 0) for name in disk.broken}}

    def _weight(self, profile: ToolProfile) -> Weight:
        offered = [
            name
            for name in self._tool_names()
            if group_admits(name, profile.subagent_allow, profile.deny, self._servers)
        ]
        return len(POWERFUL.intersection(offered)), len(offered)

    def _group(
        self,
        name: str,
        disk: GroupsFile,
        lists: Mapping[str, ToolProfile],
        chats: list[str],
        squads: Squads,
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
            # An entry over what comes with chief, which can go again.
            "changed": self._comes_with_chief(name) and name in disk.profiles,
            "editable": not problem and not disk.problem,
            "problem": problem,
            "chats": chats,
            "agents": [
                *(agent.name for agent in self._agents.using(name).values()),
                *self._runs.using(name),
            ],
            "squads": [squad for squad, names in squads.items() if name in names],
            "default": name in self._new_members(disk),
            "stranded": self._stranded(name, without(lists, name), squads, disk),
        }

    def _known(self, name: str, disk: GroupsFile) -> None:
        """Refuse a name no group has, or any while the file can't be read."""
        if disk.problem:
            raise GroupError(disk.problem)
        if name not in self._weights(disk):
            raise GroupError(f"There is no group named {name}. Open the page again.")

    def _current(
        self, was: str, before: Mapping[str, object] | None, disk: GroupsFile
    ) -> ToolProfile:
        """Return the group being changed, if it is still as the page showed it."""
        self._known(was, disk)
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

    def _check_name(self, name: str, was: str, disk: GroupsFile) -> None:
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

    def _stranded(
        self,
        name: str,
        left: Mapping[str, ToolProfile],
        squads: Squads,
        disk: GroupsFile,
    ) -> list[str]:
        """Name each chat, squad, default and subagent with no group ``left``."""
        agents = self._agents.using(name).values()
        only = [a.name for a in agents if {*a.permission_groups} == {name}]
        chats, default = self._files.naming(name), self._new_members(disk)
        return stranded(name, left, chats, squads, default, only)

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

    def _write(
        self,
        entries: Mapping[str, Mapping[str, Any] | None],
        order: Sequence[str],
        disk: GroupsFile,
        *,
        copied: str | None = None,
        new_members: Sequence[str] | None = None,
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
            edit_tool_profiles(
                entries, kept, self._path, copied=copied, new_members=new_members
            )
        except (ConfigError, OSError) as error:
            raise GroupError(f"Not saved: {error}") from error

    def _replace(
        self,
        old: str,
        new: Mapping[str, Mapping[str, Any]],
        moves: Mapping[str, list[str]],
        agents_get: str,
        order: Sequence[str],
        disk: GroupsFile,
        default: Sequence[str] | None,
    ) -> None:
        """Move a group's chats and subagents, then drop it; all of it or nothing.

        ``default`` is the new default for new squad members, if that changes. It is
        saved in the write that drops the group.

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
                self._sets.set_profiles(read_groups(self._path).profiles)
            for thread, names in moves.items():
                had = self._files.naming(old)[thread]
                self._files.set_tools_list(thread, names)
                undo.append(partial(self._files.set_tools_list, thread, had))
            for path, agent in self._agents.using(old).items():
                had = [*agent.permission_groups]
                # On a delete, one that has another group does without a new one.
                kept = moved(had, old, agents_get if new else None)
                self._agents.set_groups(path, kept or [agents_get])
                undo.append(partial(self._agents.set_groups, path, had))
            self._write({old: None}, order, disk, new_members=default)
        except (GroupError, OSError) as error:
            for step in reversed(undo):
                try:
                    step()
                except (GroupError, OSError):
                    logger.exception("could not undo a change of group %s", old)
            self._sets.set_profiles(lists)
            raise GroupError(f"Nothing was changed: {error}") from error
        self._apply()
        if new:
            self._runs.rename_group(old, agents_get)
