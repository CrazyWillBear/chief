"""Which sessions a group chat post names with ``@``."""

import re

from chief.persistence.squads import Squad
from chief.squads.text import SquadError, short_name

_EVERYONE = ("everyone", "all")
_OWNER = "owner"  # wakes no session: the owner reads every post anyway
# Code holds an @ that names no one: a decorator, a package scope.
_CODE = re.compile(r"```.*?(?:```|\Z)|`[^`\n]*`", re.DOTALL)


def _find(text: str, squad: Squad) -> tuple[list[str], list[str]]:
    """Find the thread keys a post names, and the names that are no one's."""
    everyone = [squad.leader, *squad.members]
    names = {name: [key] for key in everyone for name in (key, short_name(key))}
    names |= dict.fromkeys(_EVERYONE, everyone) | {_OWNER: []}
    known = "|".join(re.escape(name) for name in sorted(names, key=len, reverse=True))
    mention = re.compile(rf"(?<![\w./+-])@(?:({known})(?![\w-]|[.:/]\w)|(\w[\w.:/-]*))")
    found: dict[str, None] = {}
    unknown = []
    for name, stray in mention.findall(_CODE.sub(" ", text)):
        if stray:
            unknown.append(stray.rstrip(".:/-"))
        else:
            found.update(dict.fromkeys(names[name]))
    return list(found), unknown


def mentioned(text: str, squad: Squad, *, from_owner: bool = False) -> list[str]:
    """Find the sessions a new post names with ``@``, outside code.

    Args:
        text: The post.
        squad: The squad whose sessions may be named; ``@everyone`` and ``@all``
            name them all, and ``@owner`` names none.
        from_owner: Whether the owner wrote it, who is not offered ``@owner``.

    Returns:
        Their thread keys, each once, in the order named.

    Raises:
        SquadError: For a name that is not in the squad.
    """
    found, unknown = _find(text, squad)
    if unknown:
        names = [*map(short_name, (squad.leader, *squad.members)), _EVERYONE[0]]
        if not from_owner:
            names.append(_OWNER)
        valid = ", ".join(f"@{name}" for name in names)
        raise SquadError(
            f"@{unknown[0]} is not in squad {squad.name}; the names "
            f"are {valid}. Put an @ that names no one in `backticks`"
        )
    return found


def still_mentioned(text: str, squad: Squad) -> list[str]:
    """Find the sessions a stored post names that are in the squad now.

    Args:
        text: The post.
        squad: The squad as it is now; a name that has left it is passed over.
    """
    return _find(text, squad)[0]
