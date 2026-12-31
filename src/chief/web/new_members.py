"""The default groups for new squad members, as the Permission groups page keeps it."""

from collections.abc import Mapping, Sequence

from chief.config import ToolProfile
from chief.web.group_moves import moves_from
from chief.web.groups_file import GroupsFile


def default_groups(disk: GroupsFile, live: tuple[str, ...]) -> tuple[str, ...]:
    """Return the default as the file has it, or ``live`` when it can't be read.

    Args:
        disk: What config.yaml says.
        live: The default chief runs on now.
    """
    if disk.problem or disk.new_members_problem:
        return live
    return tuple(disk.new_members)


def default_notices(
    disk: GroupsFile, default: Sequence[str], usable: Sequence[str]
) -> list[str]:
    """Say in words what is wrong with the default, one text a problem.

    Args:
        disk: What config.yaml says.
        default: The default groups.
        usable: The groups a chat can be given.
    """
    notices = []
    if disk.new_members_problem:
        notices.append(
            f"{disk.new_members_problem}. The default for new squad members stays "
            f"{', '.join(default)}, and no other change can be saved until you save "
            "the default below."
        )
    if missing := [name for name in default if name not in usable]:
        gone = ", ".join(missing)
        notices.append(
            f"The default for new squad members names {gone}, which can't be used. "
            "Squads that follow the default get no new members until you untick "
            f"{gone} below and save with at least one other group ticked."
        )
    return notices


def moved_default(
    default: Sequence[str],
    old: str,
    new: str | None,
    left: Mapping[str, ToolProfile] | None,
) -> list[str] | None:
    """Return the default once a group is renamed or deleted, None if it lacks it.

    Args:
        default: The default groups.
        old: The group's name now.
        new: Its new name, or its replacement.
        left: As for :func:`moves_from`.
    """
    return moves_from({"": default}, old, new, left).get("")
