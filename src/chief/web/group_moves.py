"""Where the chats and squads naming a permission group go when it does."""

from collections.abc import Mapping, Sequence
from types import MappingProxyType

from chief.config import ToolProfile

#: The groups each squad starts its new members on, by squad name.
Squads = Mapping[str, Sequence[str]]
#: For a caller with no squads to tell of.
NO_SQUADS: Squads = MappingProxyType({})


class SquadsFirstError(Exception):
    """A change that nothing stops, and that can go on once some squads have moved.

    Squads are in the database, which only async code can write.

    Attributes:
        moves: What each squad to move is to start its new members on.
    """

    def __init__(self, moves: dict[str, list[str]]) -> None:
        """Say which squads to move.

        Args:
            moves: See the class.
        """
        super().__init__(f"move first: {', '.join(moves)}")
        self.moves = moves


def moved(names: Sequence[str], old: str, new: str | None) -> list[str]:
    """Rename a group in a list of them, or drop it.

    Args:
        names: The groups.
        old: The group's name now.
        new: Its new name, or None to drop it.

    Returns:
        The groups after that, each once.
    """
    kept = [new if name == old else name for name in names]
    return [name for name in dict.fromkeys(kept) if name]


def pickable(names: Sequence[str], lists: Mapping[str, ToolProfile]) -> list[str]:
    """Return the names of the groups a chat can be given, permissions alone included.

    Args:
        names: The names to choose from.
        lists: Every group by name.
    """
    return [n for n in names if n in lists and not lists[n].for_subagents]


def without(lists: Mapping[str, ToolProfile], gone: str) -> dict[str, ToolProfile]:
    """Return the groups that are enough for a chat to stay on once one is to go.

    Each gives a tool: a chat left with permissions alone has nothing to use them with.

    Args:
        lists: Every group by name.
        gone: The one to leave out.
    """
    return {n: p for n, p in lists.items() if n != gone and p.allow}


def left_bare(
    naming: Mapping[str, Sequence[str]], gone: str, left: Mapping[str, ToolProfile]
) -> list[str]:
    """Name the chats or squads a group is the only one of that is enough to stay on.

    Args:
        naming: The groups each has now.
        gone: The group that is to go.
        left: The groups :func:`without` it.
    """
    return [
        who
        for who, names in naming.items()
        if gone in names and not any(name in left for name in names)
    ]


def stranded(
    gone: str,
    left: Mapping[str, ToolProfile],
    chats: Mapping[str, Sequence[str]],
    squads: Squads,
    default: Sequence[str],
    agents: Sequence[str],
) -> list[str]:
    """Name, for the owner, all that needs a replacement for a group that is to go.

    Args:
        gone: The group.
        left: The groups :func:`without` it.
        chats: The groups each chat has now.
        squads: Those each squad starts its new members on.
        default: The default groups for new squad members.
        agents: The subagents it is the only group of.
    """
    return [
        *left_bare(chats, gone, left),
        *(f"squad {squad}" for squad in left_bare(squads, gone, left)),
        *left_bare({"the default for new squad members": default}, gone, left),
        *(f"subagent {agent}" for agent in agents),
    ]


def moves_from(
    naming: Mapping[str, Sequence[str]],
    old: str,
    new: str | None,
    left: Mapping[str, ToolProfile] | None,
) -> dict[str, list[str]]:
    """Say what each chat or squad naming a group has once it is renamed or deleted.

    Args:
        naming: The groups each has now; those without ``old`` are passed over.
        old: The group's name now.
        new: Its new name, or the group that replaces it.
        left: On a delete, the groups :func:`without` it: what has one of them does
            without ``new``. None on a rename.
    """
    moves = {}
    for who, names in naming.items():
        if old in names:
            replace = left is None or not any(name in left for name in names)
            moves[who] = moved(names, old, new if replace else None)
    return moves
