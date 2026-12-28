"""The squad task board's rules, as pure functions over a board.

A board maps task numbers to :class:`SquadTask`. :func:`changed` applies one
leader, owner or member change and returns the settled board: a task with an
unfinished dependency is ``waiting``, and a waiting task with none is ``todo``.
A task is *live* while it is ``todo`` or ``in_progress``; the assignees of a
live task are the ones woken, so a wake is an (assignee, task) pair that
becomes live. Storing and waking are the service's job (``squads/tasks.py``).
"""

import graphlib
from collections.abc import Mapping
from dataclasses import dataclass, replace
from typing import Any

from chief.persistence.squads import Squad
from chief.persistence.tasks import SquadTask
from chief.squads.roster import key_in
from chief.squads.text import POST_CHARS, SquadError, short_name

_NAME_CHARS = 200
RESULT_CHARS = 2_000
_SETTABLE = ("todo", "in_progress", "done", "cancelled")
READY = ("todo", "in_progress")
_MEMBER_STATUSES = ("in_progress", "done")
_LEADER_ONLY = ("name", "description", "depends_on", "assignees")


@dataclass(frozen=True)
class TaskChange:
    """What a caller asks a task to become. ``None`` leaves a field unchanged.

    An empty tuple clears ``depends_on`` or ``assignees``.
    """

    name: str | None = None
    description: str | None = None
    status: str | None = None
    result: str | None = None
    depends_on: tuple[int, ...] | None = None
    assignees: tuple[str, ...] | None = None


def settle(tasks: Mapping[int, SquadTask]) -> dict[int, SquadTask]:
    """Set each open task to ``waiting`` or ``todo`` from its dependencies.

    Args:
        tasks: The board, by number.

    Returns:
        The board with every open task's status settled.
    """
    settled = dict(tasks)
    for number, task in tasks.items():
        if not task.open:
            continue
        if unfinished(tasks, task.depends_on):
            settled[number] = replace(task, status="waiting")
        elif task.status == "waiting":
            settled[number] = replace(task, status="todo")
    return settled


def live(task: SquadTask) -> set[str]:
    """The assignees a task wakes: those of a ``todo`` or ``in_progress`` task.

    Args:
        task: The task.

    Returns:
        The thread keys that are woken by it; empty when it is not live.
    """
    return set(task.assignees) if task.status in READY else set()


def members_only(squad: Squad, board: Mapping[int, SquadTask]) -> dict[int, SquadTask]:
    """The board with departed assignees dropped from every task.

    A change is judged on this board, so a departed assignee is never woken or named.
    The sweep drops them from the stored board.

    Args:
        squad: The squad, with its current members.
        board: The tasks to judge.

    Returns:
        The same tasks, each with only the assignees still in the squad.
    """
    return {
        number: replace(
            task,
            assignees=tuple(key for key in task.assignees if key in squad.members),
        )
        for number, task in board.items()
    }


def changed(
    squad: Squad,
    tasks: Mapping[int, SquadTask],
    number: int | None,
    change: TaskChange,
    actor: str | None,
) -> dict[int, SquadTask]:
    """Apply one change to a squad's board and settle the result.

    Args:
        squad: The squad whose board it is.
        tasks: The board before the change, by number.
        number: The task to change, or None to create one.
        change: What to change; a create needs a name.
        actor: The thread key acting, or None for the owner.

    Returns:
        The settled board after the change. Equal to ``tasks`` when a member
        marks its own done task done again.

    Raises:
        SquadError: If the change is not allowed; the message says why.
    """
    member = _is_member(squad, actor)
    if number is None:
        if member:
            raise SquadError("only the leader or the owner can create a task")
        if change.name is None:
            raise SquadError("a new task needs a name")
        number = max(tasks, default=0) + 1
        current = SquadTask(number=number, name="")
    else:
        current = _task(tasks, number)
        if member:
            _member_may(actor, current, change)
            if current.status == "done" and change.status == "done":
                return dict(tasks)
            _member_finishes(current, change)
    candidate = _apply(squad, tasks, current, change)
    after = {**tasks, number: candidate}
    _check_cycles(after)
    if change.status in READY and (waiting := unfinished(tasks, candidate.depends_on)):
        raise SquadError(f"#{number} can't start until {listed(waiting)} are done")
    return settle(after)


def _is_member(squad: Squad, actor: str | None) -> bool:
    """Whether the actor is only a member; the owner and leader act freely."""
    if actor is None or actor == squad.leader:
        return False
    if actor not in squad.members:
        raise SquadError(f"{short_name(actor)} is not in squad {squad.name}")
    return True


def _task(tasks: Mapping[int, SquadTask], number: int) -> SquadTask:
    if number not in tasks:
        raise SquadError(f"there is no task #{number}")
    return tasks[number]


def _member_may(actor: str | None, task: SquadTask, change: TaskChange) -> None:
    """Refuse a member's change to a task not its own, or a move it may not make."""
    if actor not in task.assignees:
        raise SquadError(f"#{task.number} isn't assigned to you")
    if any(getattr(change, field) is not None for field in _LEADER_ONLY):
        raise SquadError("members can only change a task's status and result")
    if change.status is not None and change.status not in _MEMBER_STATUSES:
        raise SquadError("members can only set a task to in_progress or done")


def _member_finishes(task: SquadTask, change: TaskChange) -> None:
    """Refuse a member's move on a closed task, or a finish without a result."""
    if not task.open:
        raise SquadError(
            f"#{task.number} is {task.status}; only the leader can reopen it"
        )
    if change.status == "done" and not (change.result or "").strip():
        raise SquadError("finish the task with a result saying what it ended with")


def _apply(
    squad: Squad,
    tasks: Mapping[int, SquadTask],
    current: SquadTask,
    change: TaskChange,
) -> SquadTask:
    """The task with each requested field set, each one checked."""
    updates: dict[str, Any] = {}
    if change.name is not None:
        updates["name"] = _name(change.name)
    if change.description is not None:
        updates["description"] = _limited(change.description, POST_CHARS, "description")
    if change.status is not None:
        updates["status"] = _status(change.status)
    if change.result is not None:
        updates["result"] = _limited(change.result, RESULT_CHARS, "result")
    if change.depends_on is not None:
        updates["depends_on"] = _depends(tasks, change.depends_on)
    if change.assignees is not None:
        updates["assignees"] = _assignees(squad, change.assignees)
    return replace(current, **updates)


def _name(raw: str) -> str:
    name = " ".join(raw.split())
    if not name:
        raise SquadError("a task needs a name")
    if len(name) > _NAME_CHARS:
        raise SquadError(f"a task name is over {_NAME_CHARS} characters")
    return name


def _limited(raw: str, limit: int, what: str) -> str:
    text = raw.strip()
    if len(text) > limit:
        raise SquadError(f"the {what} is over {limit} characters")
    return text


def _status(status: str) -> str:
    if status == "waiting":
        raise SquadError(
            "only code sets waiting; set todo, in_progress, done or cancelled"
        )
    if status not in _SETTABLE:
        raise SquadError(f"unknown status {status!r}; use {', '.join(_SETTABLE)}")
    return status


def _depends(
    tasks: Mapping[int, SquadTask], numbers: tuple[int, ...]
) -> tuple[int, ...]:
    for number in numbers:
        if number not in tasks:
            raise SquadError(f"there is no task #{number} to depend on")
    return tuple(sorted(set(numbers)))


def _assignees(squad: Squad, names: tuple[str, ...]) -> tuple[str, ...]:
    keys = []
    for name in names:
        key = key_in(squad, name)
        if key == squad.leader:
            raise SquadError(f"{short_name(key)} leads the squad, so can't be assigned")
        keys.append(key)
    return tuple(dict.fromkeys(keys))


def _check_cycles(tasks: Mapping[int, SquadTask]) -> None:
    graph = {number: task.depends_on for number, task in tasks.items()}
    try:
        graphlib.TopologicalSorter(graph).prepare()
    except graphlib.CycleError as exc:
        cycle = " -> ".join(f"#{number}" for number in exc.args[1])
        raise SquadError(f"that would make a dependency cycle: {cycle}") from exc


def unfinished(tasks: Mapping[int, SquadTask], numbers: tuple[int, ...]) -> list[int]:
    """The dependencies among ``numbers`` that are not done yet.

    Args:
        tasks: The board, by number.
        numbers: The task numbers to check.

    Returns:
        Those numbers whose task is not ``done``, in the order given.
    """
    return [number for number in numbers if tasks[number].status != "done"]


def listed(numbers: list[int]) -> str:
    """Name task numbers for a reply, as ``#1, #2``.

    Args:
        numbers: The task numbers.
    """
    return ", ".join(f"#{number}" for number in numbers)
