"""How schedules read to the owner: one line each, and the block that lists them.

Shared by the cron tool, the delete cards and the notes, so a schedule reads the
same wherever the owner meets it.
"""

import textwrap
from collections.abc import Sequence

from chief.persistence.models import ScheduleRow

_LINE_WIDTH = 120


def schedule_line(row: ScheduleRow) -> str:
    """One schedule as ``#id [spec] description -> what it does``.

    Args:
        row: The schedule.
    """
    target = f"runs `{row.command}`" if row.command else f"wakes {row.wake_thread}"
    if row.fresh and not row.command:
        target += " (fresh)"
    return f"#{row.id} [{row.spec}] {row.description} -> {target}"


def schedules_block(
    header: str, rows: Sequence[ScheduleRow], limit: int | None = 3
) -> str:
    """A header, then one line per schedule up to ``limit``, then how many are left.

    Each line is shortened to one physical line, so a description or command the
    agent wrote cannot add lines to a card.

    Args:
        header: The first line.
        rows: The schedules to list.
        limit: The most schedules to list; None lists them all.
    """
    shown = rows if limit is None else rows[:limit]
    lines = [header]
    lines += [
        textwrap.shorten(schedule_line(row), _LINE_WIDTH, placeholder=" …")
        for row in shown
    ]
    if left := len(rows) - len(shown):
        lines.append(f"and {left} more")
    return "\n".join(lines)


def ended_note(chat: str, rows: Sequence[ScheduleRow]) -> str:
    """What a delete ended, for the one who deleted it; ``""`` when nothing did.

    Args:
        chat: The chat's short name.
        rows: The schedules the delete ended.
    """
    return schedules_block(f"{chat}'s schedules that ended:", rows) if rows else ""


def ending_refusal(ending: str, retry: str) -> str:
    """The reason a delete is refused because it would end schedules.

    Args:
        ending: What ``SessionManager.ending_note`` named.
        retry: The command that deletes them too.
    """
    return f"not deleted; {ending}\nTo delete it and end them too: {retry}"
