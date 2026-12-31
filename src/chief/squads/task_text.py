"""Wording for the task board: the lines a prompt, a mail or a reply carries.

Every reply says what happened and what comes next, in plain words. Go mail
never carries a result: results travel in their own ``peer`` mail.
"""

from collections.abc import Container, Mapping, Sequence

from chief.persistence.squads import Squad
from chief.persistence.tasks import SquadTask
from chief.persistence.worktrees import Worktree
from chief.squads.task_rules import READY, listed, live, unfinished
from chief.squads.text import short_names


def task_line(task: SquadTask, tasks: Mapping[int, SquadTask]) -> str:
    """Name a task on one line: its number, status, name and assignees.

    Args:
        task: The task.
        tasks: The board, to name what a waiting task waits on.

    Returns:
        A line such as ``#12 [waiting on #9] name (frontend)``.
    """
    status = task.status
    if status == "waiting":
        status = f"waiting on {listed(unfinished(tasks, task.depends_on))}"
    who = f" ({short_names(task.assignees)})" if task.assignees else ""
    return f"#{task.number} [{status}] {task.name}{who}"


def task_detail(task: SquadTask, tasks: Mapping[int, SquadTask]) -> str:
    """A task's line, with its description under it when it has one.

    Args:
        task: The task.
        tasks: The board, as for :func:`task_line`.
    """
    line = task_line(task, tasks)
    return f"{line}\n  {task.description}" if task.description else line


def go_text(task: SquadTask, *, temporary: bool) -> str:
    """Write the mail that wakes a task's assignees: the task and how to report it.

    Args:
        task: The task that is ready to start.
        temporary: Whether the reader is a temporary member, which reports its last
            open task by finishing.
    """
    lines = [f"Task #{task.number} is ready for you: {task.name}."]
    if task.description:
        lines.append(task.description)
    if len(task.assignees) > 1:
        lines.append(
            f"Assigned to {short_names(task.assignees)}; any one of you can finish it."
        )
    mark_done = (
        f"squad_task: action=update, number={task.number}, status=done, and a note "
        "saying what it ended with"
    )
    # Both ways, not the one that fits now: it may be given more tasks after this.
    lines.append(
        "Once all your work is finished, call finish with the result: it marks this "
        "task done and reports it. If you have other open tasks, mark only this one "
        f"done instead, with {mark_done}; finish closes all your open tasks."
        if temporary
        else f"When it's finished, report it with {mark_done}; without squad_task, "
        "send your leader one send_msg saying what it ended with instead."
    )
    return "\n".join(lines)


def branches_of(task: SquadTask, worktrees: Mapping[str, Worktree]) -> tuple[str, ...]:
    """The branches a task's assignees work on, for the task to keep once it is done.

    Args:
        task: The task becoming done.
        worktrees: The squad's worktrees, by session. An assignee who has left has none.

    Returns:
        Each assignee's branch that has a worktree, in assignee order.
    """
    return tuple(worktrees[key].branch for key in task.assignees if key in worktrees)


def results_text(task: SquadTask, tasks: Mapping[int, SquadTask]) -> str:
    """List what a task's dependencies ended with, for the mail that wakes it.

    Args:
        task: The task being woken.
        tasks: The board, by number.

    Returns:
        The results, one dependency per line; empty if it has no dependencies.
    """
    if not task.depends_on:
        return ""
    lines = [
        f"#{number} {tasks[number].name}{_branch_note(tasks[number])}: "
        f"{tasks[number].result or 'no completion note'}"
        for number in task.depends_on
    ]
    return f"Results of what #{task.number} waited on:\n" + "\n".join(lines)


def _branch_note(dep: SquadTask) -> str:
    if not dep.branches:
        return ""
    many = len(dep.branches) > 1
    return (
        f" ({'branches' if many else 'branch'} {', '.join(dep.branches)}; "
        f"if {'one' if many else 'it'} no longer exists, it was already merged or had "
        "no commits)"
    )


def shown_tasks(
    squad: Squad, thread_key: str, tasks: Mapping[int, SquadTask]
) -> list[SquadTask]:
    """The open tasks a session is told of: all of them, or a member's own.

    Args:
        squad: The squad.
        thread_key: The session.
        tasks: The board, by number.
    """
    return [
        task
        for task in tasks.values()
        if task.open and (thread_key == squad.leader or thread_key in task.assignees)
    ]


def open_section(squad: Squad, thread_key: str, tasks: Mapping[int, SquadTask]) -> str:
    """Name a session's open tasks, as its turn starts or as it takes the lead.

    The leader gets every open task as a line. A member gets only its own,
    with their descriptions.

    Args:
        squad: The squad.
        thread_key: The session the block is for.
        tasks: The board, by number.

    Returns:
        The section, or an empty string when there are no open tasks to name.
    """
    describe = task_line if thread_key == squad.leader else task_detail
    lines = [describe(task, tasks) for task in shown_tasks(squad, thread_key, tasks)]
    if not lines:
        return ""
    return "Open tasks on this squad's board:\n" + "\n".join(lines)


def stall_text(open_tasks: Sequence[SquadTask], tasks: Mapping[int, SquadTask]) -> str:
    """Remind a leader that its squad has open tasks and nothing running on them.

    Args:
        open_tasks: The open tasks, in order.
        tasks: The board, by number.
    """
    lines = [
        "Nothing in the squad is running, but these tasks are still open:",
        *(task_line(task, tasks) for task in open_tasks),
        "Say what happens next: finish them, reassign them, or cancel them.",
    ]
    return "\n".join(lines)


def outcome(
    before: Mapping[int, SquadTask],
    after: Mapping[int, SquadTask],
    number: int,
    shown: Container[int] | None = None,
) -> str:
    """Say what a change did to its task and the tasks waiting on it.

    Args:
        before: The board before the change.
        after: The settled board after it.
        number: The task changed or created.
        shown: The task numbers the reader may hear of; None for all of them.

    Returns:
        The sentences, joined with spaces.
    """
    followers = [
        other
        for other in sorted(after)
        if other != number
        and number in after[other].depends_on
        and (shown is None or other in shown)
    ]
    sentences = [_own(before, after, number)]
    sentences += [_follow(before, after, other) for other in followers]
    return " ".join(sentence for sentence in sentences if sentence)


def _own(
    before: Mapping[int, SquadTask], after: Mapping[int, SquadTask], number: int
) -> str:
    task = after[number]
    prev = before.get(number)
    woke = live(task) - (live(prev) if prev else set())
    if task.assignees and task.assignees != (prev.assignees if prev else ()):
        return _assigned(after, task, woke)
    if prev is None:
        return _created(after, task)
    if prev.assignees and not task.assignees:
        return f"#{number} is unassigned."
    if task.status == "waiting" and prev.status != "waiting":
        return f"#{number} is now waiting. {_waiting(after, task)}"
    if task.status != prev.status:
        suffix = " They're being woken now." if woke else _quiet(prev, task, woke)
        return f"#{number} is now {task.status}.{suffix}"
    return f"#{number} updated.{_quiet(prev, task, woke)}"


def _assigned(after: Mapping[int, SquadTask], task: SquadTask, woke: set[str]) -> str:
    head = f"#{task.number} assigned to {short_names(task.assignees)}"
    if task.status == "waiting":
        return f"{head}. {_waiting(after, task)}"
    if woke:
        return f"{head}; they're being woken now."
    return f"{head}."


def _created(after: Mapping[int, SquadTask], task: SquadTask) -> str:
    head = f"created #{task.number}."
    if task.status == "waiting":
        return f"{head} {_waiting(after, task)}"
    if task.status in READY:
        return f"{head} Nobody is assigned, so nothing starts until someone is."
    return head


def _waiting(after: Mapping[int, SquadTask], task: SquadTask) -> str:
    waits = listed(unfinished(after, task.depends_on))
    return f"Waiting on {waits}. {_tail(after, task)}"


def _tail(after: Mapping[int, SquadTask], task: SquadTask) -> str:
    cancelled = _cancelled(after, task)
    if cancelled:
        return (
            f"It stays waiting until you remove the dependency on {listed(cancelled)} "
            "or cancel it."
        )
    if task.assignees:
        return "They'll be woken automatically when it's done."
    return "The leader will be told when it is ready."


def _quiet(prev: SquadTask, task: SquadTask, woke: set[str]) -> str:
    """Warn that a live task's assignees are not woken by an edit or a cancel."""
    if live(prev) and not woke and task.status in (prev.status, "cancelled"):
        return " Its assignees aren't woken for that; message them."
    return ""


def _follow(
    before: Mapping[int, SquadTask], after: Mapping[int, SquadTask], number: int
) -> str:
    task = after[number]
    prev = before[number]
    if task.status == "waiting" and _cancelled(after, task):
        waits = listed(unfinished(after, task.depends_on))
        return f"#{number} is waiting on {waits}. {_tail(after, task)}"
    if prev.status == "waiting" and task.status in READY:
        if task.assignees:
            return f"#{number} is ready; woken: {short_names(task.assignees)}."
        return f"#{number} is ready; nobody is assigned to it."
    if task.status == "waiting" and prev.status != "waiting":
        waits = listed(unfinished(after, task.depends_on))
        return f"#{number} is waiting again on {waits}."
    return ""


def _cancelled(after: Mapping[int, SquadTask], task: SquadTask) -> list[int]:
    return [number for number in task.depends_on if after[number].status == "cancelled"]
