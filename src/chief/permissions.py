"""The ``permissions`` block: what a chat may reach, beside which tools it has.

A permission group and a chat's Settings.yaml hold the same block. A chat's own entry
beats its groups; among the default and the groups the widest wins
(``chief.agent.tool_sets``).
"""

from collections.abc import Awaitable, Callable, Iterable
from dataclasses import asdict, dataclass
from typing import Any, Final, Literal, get_args

#: Whose messages a chat's shell may read: its own, or every chat's.
ChatScope = Literal["own", "all"]
#: Whether a command in a chat's shell gets the internet: never, after asking, at once.
Internet = Literal["no", "ask", "yes"]

#: Which files a chat's file tools reach: those in its own folders, or any.
Files = Literal["own", "any"]

#: Whether a thread may read every chat now; None for one that is no chat.
ReadsAll = Callable[[str], Awaitable[bool | None]]


@dataclass(frozen=True)
class Permissions:
    """One ``permissions`` block; None is an entry it does not have."""

    chats: ChatScope | None = None
    internet: Internet | None = None
    files: Files | None = None

    def entries(self) -> dict[str, str]:
        """Return the entries it has, by name."""
        return {name: value for name, value in asdict(self).items() if value}


#: What each entry may be, from narrowest to widest.
CHOICES: Final[dict[str, tuple[str, ...]]] = {
    "chats": get_args(ChatScope),
    "internet": get_args(Internet),
    "files": get_args(Files),
}
#: What a block that can't be read counts as.
NARROWEST = Permissions(chats="own", internet="no", files="own")
# YAML 1.1 reads a bare yes or no as a boolean.
_WORDS: Final = {True: "yes", False: "no"}


def defaults(*, other_people: bool) -> Permissions:
    """Return what a chat has where neither it nor its groups say anything.

    Args:
        other_people: Whether the chat reaches anyone but the owner.
    """
    files: Files = "own" if other_people else "any"
    return Permissions(chats="own", internet="ask", files=files)


def widest(blocks: Iterable[Permissions], *, other_people: bool) -> Permissions:
    """Return the widest of each entry among a chat's defaults and some blocks.

    Args:
        blocks: The blocks; each only gives, and none takes away.
        other_people: Whether the chat reaches anyone but the owner.
    """
    held = [b.entries() for b in (defaults(other_people=other_people), *blocks)]
    # Any: the names and values are CHOICES' own.
    found: dict[str, Any] = {
        name: max((e[name] for e in held if name in e), key=order.index)
        for name, order in CHOICES.items()
    }
    return Permissions(**found)


def kept_by_copy(permissions: Permissions) -> dict[str, str]:
    """Return the entries a chat made by a chat with ``permissions`` copies.

    Those no wider than the default where other people write, as the new chat may be
    such a one: a wider entry is the owner's to give.

    Args:
        permissions: The maker's own block.
    """
    default = defaults(other_people=True).entries()
    return {
        name: value
        for name, value in permissions.entries().items()
        if CHOICES[name].index(value) <= CHOICES[name].index(default[name])
    }


def narrower(held: Permissions, given: Permissions) -> dict[str, str]:
    """Return the entries of ``held`` that are narrower than those of ``given``.

    Args:
        held: Every entry of what a chat has.
        given: Every entry of what another would get.
    """
    wide = given.entries()
    return {
        name: value
        for name, value in held.entries().items()
        if CHOICES[name].index(value) < CHOICES[name].index(wide[name])
    }


def read_permissions(raw: object) -> tuple[Permissions, str | None]:
    """Read a ``permissions`` block.

    Args:
        raw: The block as YAML gave it.

    Returns:
        The permissions, a bad entry as its narrowest value, and what is bad, if
        anything is.
    """
    if not isinstance(raw, dict):
        return NARROWEST, "'permissions' must be a mapping"
    found: dict[str, Any] = {}
    problems = []
    for name, choices in CHOICES.items():
        if name not in raw:
            continue
        value = raw[name]
        value = _WORDS[value] if isinstance(value, bool) else value
        if value not in choices:
            problems.append(
                f"{name} must be {', '.join(choices[:-1])} or {choices[-1]}"
            )
            value = choices[0]
        found[name] = value
    if unknown := sorted(str(key) for key in raw if key not in CHOICES):
        problems.append(f"has unknown {', '.join(unknown)}")
    problem = f"'permissions' {'; '.join(problems)}" if problems else None
    return Permissions(**found), problem
