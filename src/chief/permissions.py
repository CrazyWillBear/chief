"""The ``permissions`` block: what a chat may reach, beside which tools it has.

A permission group and a chat's Settings.yaml hold the same block. A chat's own entry
beats its groups; among the groups the widest wins (``chief.agent.tool_sets``).
"""

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Literal

#: Whose messages a chat's shell may read: its own, or every chat's.
ChatScope = Literal["own", "all"]

#: Whether a thread may read every chat now; None for one that is no chat.
ReadsAll = Callable[[str], Awaitable[bool | None]]


@dataclass(frozen=True)
class Permissions:
    """One ``permissions`` block; None is an entry it does not have."""

    chats: ChatScope | None = None


def read_permissions(raw: object) -> tuple[Permissions, str | None]:
    """Read a ``permissions`` block.

    Args:
        raw: The block as YAML gave it.

    Returns:
        The permissions, a bad entry as its narrowest value, and what is bad, if
        anything is.
    """
    narrowest = Permissions(chats="own")
    if not isinstance(raw, dict):
        return narrowest, "'permissions' must be a mapping"
    chats = raw.get("chats")
    if "chats" in raw and chats not in ("own", "all"):
        return narrowest, "'permissions' chats must be own or all"
    if unknown := sorted(str(key) for key in raw if key != "chats"):
        return Permissions(chats), f"'permissions' has unknown {', '.join(unknown)}"
    return Permissions(chats), None
