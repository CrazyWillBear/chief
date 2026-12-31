"""The squad task board's rules, as pure functions over a board.

A board maps task numbers to :class:`SquadTask`. :func:`changed` applies one
leader, owner or member change and returns the settled board: a task with an
unfinished dependency is ``waiting``, and a waiting task with none is ``todo``.
A task is *live* while it is ``todo`` or ``in_progress``; the assignees of a
live task are the ones woken, so a wake is an (assignee, task) pair that
becomes live. Storing and waking are the service's job (``squads/tasks.py``).
"""

import graphlib
import time
from collections.abc import Mapping
from dataclasses import dataclass, field, replace
from typing import Any

from chief.persistence.squads import Squad
from chief.persistence.tasks import SquadTask, TaskNote
from chief.squads.roster import key_in
from chief.squads.task_notes import notes_text, with_note
from chief.squads.text import POST_CHARS, SquadError, limited, short_name

_NAME_CHARS = 200
# The text a leader's assignment shows its approver and judge, and so is compared.
SHOWN_ARGS = ("task_name", "task_description", "task_notes")
_SETTABLE = ("todo", "in_progress", "done", "cancelled")
READY = ("todo", "in_progress")
_MEMBER_STATUSES = ("in_progress", "done")
_LEADER_ONLY = ("name", "description", "depends_on", "assignees")


@dataclass(frozen=True)
class TaskChange:
    """What a caller asks a task to become. ``None`` leaves a field unchanged.

    An empty tuple clears ``depends_on`` or ``assignees``. ``note`` is a note to add,
    written ``at``; with the move to done it is the completion note.
    ``task_name``, ``task_description`` and ``task_notes`` are the text shown for
    approval: they are compared with the task and never applied.
    """

    name: str | None = None
    description: str | None = None
    status: str | None = None
    note: str | None = None
    depends_on: tuple[int, ...] | None = None
    assignees: tuple[str, ...] | None = None
    task_name: str | None = None
    task_description: str | None = None
    task_notes: str | None = None
    at: float = field(default_factory=time.time)

    @property
    def note_text(self) -> str:
        """The note without the space around it; empty when there is none."""
        return (self.note or "").strip()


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


def sees_only_own(squad: Squad, actor: str | None) -> bool:
    """Whether a session sees only its own tasks, as a cut-off member does.

    Args:
        squad: The squad.
        actor: The thread key reading, or None for the owner.
    """
    return squad.members_isolated and actor is not None and actor != squad.leader


def shown_to(
    squad: Squad, actor: str | None, board: Mapping[int, SquadTask]
) -> set[int] | None:
    """The task numbers a session may see; None when it sees the whole board.

    Args:
        squad: The squad.
        actor: The thread key reading, or None for the owner.
        board: The tasks, by number.
    """
    if not sees_only_own(squad, actor):
        return None
    return {number for number, task in board.items() if actor in task.assignees}


def seen_by(
    squad: Squad, actor: str | None, board: Mapping[int, SquadTask]
) -> Mapping[int, SquadTask]:
    """The board as a session reads it: a cut-off member learns of no other one.

    A task it shares shows it neither the other member, that member's notes, nor
    a result that member wrote.

    Args:
        squad: The squad.
        actor: The thread key reading, or None for the owner.
        board: The tasks, by number.
    """
    if not sees_only_own(squad, actor):
        return board
    heard = (actor, squad.leader, None)  # None is the owner
    seen: dict[int, SquadTask] = {}
    for number, task in board.items():
        notes = tuple(note for note in task.notes if note.author in heard)
        seen[number] = replace(
            task,
            assignees=tuple(key for key in task.assignees if key == actor),
            notes=notes,
            result=task.result if any(n.text == task.result for n in notes) else "",
        )
    return seen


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
            if sees_only_own(squad, actor) and actor not in current.assignees:
                raise SquadError(f"there is no task #{number}")
            _member_may(actor, current, change)
            if current.status == "done" and change.status == "done":
                return dict(tasks)
            _member_finishes(squad, tasks, current, change, actor)
    _check_shown(squad, current, change)
    note = TaskNote(actor, change.at, change.note_text)
    candidate = with_note(current, _apply(squad, tasks, current, change), note)
    after = {**tasks, number: candidate}
    _check_cycles(after)
    if change.status in READY and (waiting := unfinished(tasks, candidate.depends_on)):
        raise SquadError(f"#{number} can't start until {listed(waiting)} are done")
    return settle(after)


def shown_text(squad: Squad, task: SquadTask) -> dict[str, str]:
    """The whole text of a task, which a leader's assignment shows its approver.

    Args:
        squad: The squad whose task it is.
        task: The task as stored.

    Returns:
        ``task_name``, ``task_description`` and, when it has any, ``task_notes``.
    """
    shown = {"task_name": task.name, "task_description": task.description}
    if notes := notes_text(squad, None, task):
        shown["task_notes"] = notes
    return shown


def _check_shown(squad: Squad, task: SquadTask, change: TaskChange) -> None:
    """Refuse a change whose shown text is no longer the task's.

    A call that shows any text shows the name; one whose own description replaces the
    stored one leaves that out.
    """
    if change.task_name is None:
        return
    shown = shown_text(squad, task)
    if (
        change.task_name != shown["task_name"]
        or change.task_description not in (None, shown["task_description"])
        or change.task_notes != shown.get("task_notes")
    ):
        raise SquadError(
            f"#{task.number}'s name, description or notes changed after it was shown "
            "for approval, so nothing was changed; make the call again"
        )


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
        raise SquadError("members can only change a task's status or add a note")
    if change.status is not None and change.status not in _MEMBER_STATUSES:
        raise SquadError("members can only set a task to in_progress or done")


def _member_finishes(
    squad: Squad,
    tasks: Mapping[int, SquadTask],
    task: SquadTask,
    change: TaskChange,
    actor: str | None,
) -> None:
    """Refuse a member's move on a closed task, or one ``finish`` should make."""
    if not task.open:
        raise SquadError(
            f"#{task.number} is {task.status}; only the leader can reopen it"
        )
    if change.status != "done" or actor not in squad.temporary:
        return
    if not any(
        other.open and actor in other.assignees
        for number, other in tasks.items()
        if number != task.number
    ):
        raise SquadError(
            "it is your last open task; call finish with the result, which marks it "
            "done and reports it"
        )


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
        updates["description"] = limited(change.description, POST_CHARS, "description")
    if change.status is not None:
        updates["status"] = _status(change.status)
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
