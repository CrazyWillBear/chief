"""The permission groups as config.yaml has them now, for the Permission groups page."""

from collections.abc import Sequence
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

import yaml

from chief.config import ConfigError, ToolProfile, load_raw
from chief.config.coerce import mapping, new_member_groups, tool_profile
from chief.config.schema import NEW_MEMBER_GROUPS

#: What an entry's ``color`` may be; the values are in ``static/chat.css``.
COLORS = ("ink", "purple", "blue", "teal", "green", "gold", "rust", "berry")


@dataclass
class GroupsFile:
    """config.yaml's groups as the file has them now.

    Attributes:
        profiles: The entries that can be used.
        colors: Every entry's color, one of ``COLORS``.
        broken: Why each other entry can't be used.
        order: The raw ``tool_list_order``.
        new_members: The default groups for new squad members.
        new_members_problem: Why the file's own default can't be used, or None.
        problem: Why the file could not be read at all, or None.
    """

    profiles: dict[str, ToolProfile] = field(default_factory=dict)
    colors: dict[str, str] = field(default_factory=dict)
    broken: dict[str, str] = field(default_factory=dict)
    order: object = None
    new_members: Sequence[str] = NEW_MEMBER_GROUPS
    new_members_problem: str | None = None
    problem: str | None = None


def read_groups(path: Path) -> GroupsFile:
    """Read the groups a config.yaml has, one entry at a time.

    Args:
        path: The file.
    """
    disk = GroupsFile()
    try:
        raw = load_raw(path)
        entries = mapping(raw.get("tool_profiles"), "tool_profiles")
    except (ConfigError, yaml.YAMLError, OSError, UnicodeDecodeError) as error:
        disk.problem = f"config.yaml can't be read, so nothing can change: {error}"
        return disk
    disk.order = raw.get("tool_list_order")
    try:
        disk.new_members = new_member_groups(raw.get("new_member_groups"))
    except ConfigError as error:
        disk.new_members_problem = str(error)
    for key, spec in entries.items():
        name = str(key)
        color = spec.get("color") if isinstance(spec, dict) else None
        disk.colors[name] = color if color in COLORS else COLORS[0]
        try:
            disk.profiles[name] = tool_profile(name, spec)
        except ConfigError as error:
            disk.broken[name] = str(error)
    return disk


def as_shown(profile: ToolProfile) -> dict[str, Any]:
    """Return what the page shows and changes of a group.

    Args:
        profile: The group.
    """
    return {
        "allow": list(profile.allow),
        "deny": list(profile.deny),
        "permissions": asdict(profile.permissions),
    }
