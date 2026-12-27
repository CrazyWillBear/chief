"""``/squad tasks``: the owner's reading and editing of a squad's task board.

The command only reads words and flags; :class:`TaskBoard` makes every rule and
change. ``none`` clears ``--assign`` or ``--after``.
"""

from collections.abc import Mapping

from chief.squads.task_rules import TaskChange
from chief.squads.tasks import TaskBoard
from chief.squads.text import SquadError

USAGE = (
    'tasks <squad> [<n> | add "<name>" | edit <n>] '
    "[--name --desc --assign --after --status --result]"
)


async def tasks_command(
    tasks: TaskBoard, words: list[str], values: Mapping[str, str]
) -> str:
    """Run ``/squad tasks`` over its words and flags.

    Args:
        tasks: The task board that makes each change and reads it back.
        words: The squad, then ``<n>``, ``add "<name>"`` or ``edit <n>``, or nothing.
        values: The flags that take a value, by name without dashes.

    Returns:
        The listing, or what the change did.

    Raises:
        SquadError: On a bad shape, a bad number or a refused change.
    """
    squad, *rest = words
    match rest:
        case [] if not values:
            return await tasks.listing(None, squad_name=squad)
        case [number] if not values and number not in ("add", "edit"):
            return await tasks.listing(None, _number(number), squad)
        case ["add", name] if "name" not in values:
            return await tasks.create(None, _change(values, name), squad)
        case ["edit", number]:
            return await tasks.update(None, _number(number), _change(values), squad)
    raise SquadError(f"expected /squad {USAGE}")


def _change(values: Mapping[str, str], name: str | None = None) -> TaskChange:
    return TaskChange(
        name=name or values.get("name"),
        description=values.get("desc"),
        status=values.get("status"),
        result=values.get("result"),
        depends_on=_numbers(values["after"]) if "after" in values else None,
        assignees=_names(values["assign"]) if "assign" in values else None,
    )


def _number(text: str) -> int:
    digits = text.removeprefix("#")
    if not digits.isdecimal():
        raise SquadError(f"{text!r} is not a task number, such as 3")
    return int(digits)


def _numbers(text: str) -> tuple[int, ...]:
    return () if text == "none" else tuple(_number(part) for part in text.split(","))


def _names(text: str) -> tuple[str, ...]:
    return () if text == "none" else tuple(part.strip() for part in text.split(","))
