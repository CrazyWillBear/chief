"""The task board's rules: one case per rule, over a plain board and squad."""

from dataclasses import replace
from typing import Any

import pytest

from chief.peers.envelope import CHIEF
from chief.persistence.squads import Squad
from chief.persistence.tasks import SquadTask, TaskNote
from chief.squads.task_notes import KEPT_NOTES, NOTE_CHARS, RESULT_CHARS, notes_text
from chief.squads.task_rules import TaskChange, changed, live, settle, shown_text
from chief.squads.text import SquadError

LEAD = "web:lead"
A = "web:a"
B = "web:b"


@pytest.fixture
def squad() -> Squad:
    return Squad(
        id=1,
        name="site",
        leader=LEAD,
        leader_made=False,
        key="1@x",
        members={A: False, B: False},
    )


def board(*tasks: SquadTask) -> dict[int, SquadTask]:
    return {task.number: task for task in tasks}


def task(number: int, **fields: Any) -> SquadTask:
    return SquadTask(number=number, name=f"t{number}", **fields)


def test_the_owner_creates_the_next_number_as_todo(squad: Squad) -> None:
    after = changed(squad, board(task(1)), None, TaskChange(name="build"), None)

    assert after[2] == SquadTask(number=2, name="build", status="todo")


def test_a_new_task_with_an_unfinished_dependency_starts_waiting(squad: Squad) -> None:
    tasks = board(task(1, status="in_progress"))

    after = changed(squad, tasks, None, TaskChange(name="ship", depends_on=(1,)), None)

    assert (after[2].status, after[2].depends_on) == ("waiting", (1,))


def test_finishing_the_last_dependency_makes_a_waiting_task_ready(squad: Squad) -> None:
    tasks = board(task(1, status="todo"), task(2, status="waiting", depends_on=(1,)))

    after = changed(squad, tasks, 1, TaskChange(status="done", note="ok"), None)

    assert after[2].status == "todo"


def test_a_cancelled_dependency_keeps_its_dependents_waiting(squad: Squad) -> None:
    tasks = board(task(1, status="todo"), task(2, status="todo", depends_on=(1,)))

    after = changed(squad, tasks, 1, TaskChange(status="cancelled"), None)

    assert after[2].status == "waiting"


def test_settle_waits_an_in_progress_task_with_new_dependencies() -> None:
    tasks = board(task(1), task(2, status="in_progress", depends_on=(1,)))

    assert settle(tasks)[2].status == "waiting"


def test_nobody_can_set_waiting_by_hand(squad: Squad) -> None:
    with pytest.raises(SquadError, match="only code sets waiting"):
        changed(squad, board(task(1)), 1, TaskChange(status="waiting"), None)


def test_an_unknown_status_is_refused(squad: Squad) -> None:
    with pytest.raises(SquadError, match="unknown status"):
        changed(squad, board(task(1)), 1, TaskChange(status="review"), None)


def test_a_waiting_task_cannot_start_and_the_error_names_its_dependencies(
    squad: Squad,
) -> None:
    tasks = board(task(1, status="todo"), task(2, status="waiting", depends_on=(1,)))

    with pytest.raises(SquadError, match="#1"):
        changed(squad, tasks, 2, TaskChange(status="in_progress"), None)


def test_a_dependency_cycle_is_refused(squad: Squad) -> None:
    tasks = board(task(1, depends_on=(2,)), task(2))

    with pytest.raises(SquadError, match="cycle"):
        changed(squad, tasks, 2, TaskChange(depends_on=(1,)), None)


def test_a_task_that_depends_on_itself_is_refused(squad: Squad) -> None:
    with pytest.raises(SquadError, match="cycle"):
        changed(squad, board(task(1)), 1, TaskChange(depends_on=(1,)), None)


def test_an_unknown_dependency_is_refused(squad: Squad) -> None:
    with pytest.raises(SquadError, match="no task #9"):
        changed(
            squad, board(task(1)), None, TaskChange(name="x", depends_on=(9,)), None
        )


def test_an_assignee_outside_the_squad_is_refused(squad: Squad) -> None:
    with pytest.raises(SquadError, match="not in squad site"):
        changed(squad, board(task(1)), 1, TaskChange(assignees=("zed",)), None)


def test_the_leader_cannot_be_assigned(squad: Squad) -> None:
    with pytest.raises(SquadError, match="leads the squad"):
        changed(squad, board(task(1)), 1, TaskChange(assignees=("lead",)), None)


def test_assignees_resolve_from_short_names(squad: Squad) -> None:
    after = changed(squad, board(task(1)), 1, TaskChange(assignees=("a",)), None)

    assert after[1].assignees == (A,)


def test_a_member_cannot_create(squad: Squad) -> None:
    with pytest.raises(SquadError, match="can't create|only the leader"):
        changed(squad, board(task(1)), None, TaskChange(name="x"), A)


def test_a_member_cannot_touch_a_task_assigned_to_another(squad: Squad) -> None:
    tasks = board(task(1, status="todo", assignees=(B,)))

    with pytest.raises(SquadError, match="isn't assigned to you"):
        changed(squad, tasks, 1, TaskChange(status="in_progress"), A)


def test_a_member_changes_only_status_and_adds_notes(squad: Squad) -> None:
    tasks = board(task(1, status="todo", assignees=(A,)))

    with pytest.raises(SquadError, match="only change a task's status or add a note"):
        changed(squad, tasks, 1, TaskChange(name="renamed"), A)


def test_a_member_sets_only_in_progress_or_done(squad: Squad) -> None:
    tasks = board(task(1, status="in_progress", assignees=(A,)))

    with pytest.raises(SquadError, match="in_progress or done"):
        changed(squad, tasks, 1, TaskChange(status="todo"), A)


def test_an_assignee_the_leader_and_the_owner_each_add_a_note(squad: Squad) -> None:
    tasks = board(task(1, status="in_progress", assignees=(A,)))

    for at, actor in enumerate([A, LEAD, None]):
        tasks = changed(squad, tasks, 1, TaskChange(note=" halfway ", at=at), actor)

    assert tasks[1].notes == (
        TaskNote(A, 0, "halfway"),
        TaskNote(LEAD, 1, "halfway"),
        TaskNote(None, 2, "halfway"),
    )
    assert (tasks[1].status, tasks[1].result) == ("in_progress", "")


def test_a_blank_note_is_no_note(squad: Squad) -> None:
    tasks = board(task(1, assignees=(A,)))

    assert changed(squad, tasks, 1, TaskChange(note=" \n "), A) == tasks


def test_a_member_adds_no_note_to_a_task_that_is_closed_or_anothers(
    squad: Squad,
) -> None:
    tasks = board(
        task(1, status="done", assignees=(A,)), task(2, status="todo", assignees=(B,))
    )

    with pytest.raises(SquadError, match="#1 is done"):
        changed(squad, tasks, 1, TaskChange(note="late"), A)
    with pytest.raises(SquadError, match="#2 isn't assigned to you"):
        changed(squad, tasks, 2, TaskChange(note="mine"), A)


def test_a_task_keeps_its_newest_notes(squad: Squad) -> None:
    full = tuple(TaskNote(A, n, str(n)) for n in range(KEPT_NOTES))
    tasks = board(task(1, assignees=(A,), notes=full))

    after = changed(squad, tasks, 1, TaskChange(note="new", at=500), A)

    assert after[1].notes == (*full[1:], TaskNote(A, 500, "new"))


def test_a_completion_note_is_both_a_note_and_the_result(squad: Squad) -> None:
    tasks = board(task(1, status="in_progress", assignees=(A,)))

    after = changed(squad, tasks, 1, TaskChange(status="done", note="shipped", at=3), A)

    assert (after[1].status, after[1].result) == ("done", "shipped")
    assert after[1].notes == (TaskNote(A, 3, "shipped"),)


@pytest.mark.parametrize("actor", [A, LEAD])
def test_a_member_and_the_leader_cannot_finish_without_a_note(
    squad: Squad, actor: str
) -> None:
    tasks = board(task(1, status="in_progress", assignees=(A,)))

    for note in (None, "  "):
        with pytest.raises(SquadError, match="with a `note`"):
            changed(squad, tasks, 1, TaskChange(status="done", note=note), actor)


def test_the_owner_may_finish_without_a_note(squad: Squad) -> None:
    tasks = board(task(1, status="in_progress"))

    after = changed(squad, tasks, 1, TaskChange(status="done"), None)

    assert (after[1].status, after[1].result, after[1].notes) == ("done", "", ())


@pytest.mark.parametrize(
    ("actor", "note"), [(None, ""), (LEAD, "redone"), (A, "redone")]
)
def test_finishing_a_reopened_v0_26_0_task_keeps_its_old_result_as_a_note(
    squad: Squad, actor: str | None, note: str
) -> None:
    old = task(1, status="in_progress", assignees=(A,), result="first try")

    after = changed(
        squad, board(old), 1, TaskChange(status="done", note=note, at=9), actor
    )

    kept = TaskNote(CHIEF, 9, "earlier result: first try")
    added = (TaskNote(actor, 9, note),) if note else ()
    assert (after[1].result, after[1].notes) == (note, (kept, *added))
    assert "first try" in notes_text(squad, LEAD, after[1])


def test_a_result_that_is_already_a_note_is_not_kept_twice(squad: Squad) -> None:
    first = TaskNote(A, 1, "first try")
    old = task(1, status="in_progress", result="first try", notes=(first,))

    change = TaskChange(status="done", note="new", at=2)
    after = changed(squad, board(old), 1, change, LEAD)

    assert after[1].notes == (first, TaskNote(LEAD, 2, "new"))


def test_a_temporary_member_ends_its_last_open_task_with_finish(squad: Squad) -> None:
    squad = replace(squad, temporary={A})
    done = TaskChange(status="done", note="shipped")
    tasks = board(task(1, assignees=(A,)), task(2, assignees=(A,)))

    after = changed(squad, tasks, 1, done, A)

    assert after[1].status == "done"
    with pytest.raises(SquadError, match="call finish with the result"):
        changed(squad, after, 2, done, A)


def test_a_member_marking_its_done_task_done_changes_nothing(squad: Squad) -> None:
    tasks = board(task(1, status="done", result="x", assignees=(A,)))

    assert changed(squad, tasks, 1, TaskChange(status="done"), A) == tasks


def test_a_member_cannot_reopen_a_closed_task(squad: Squad) -> None:
    tasks = board(task(1, status="cancelled", assignees=(A,)))

    with pytest.raises(SquadError, match="only the leader can reopen"):
        changed(squad, tasks, 1, TaskChange(status="in_progress"), A)


def test_the_leader_can_mark_a_stopped_members_task_done(squad: Squad) -> None:
    tasks = board(
        task(1, status="in_progress", assignees=(A,)),
        task(2, status="waiting", depends_on=(1,)),
    )

    after = changed(squad, tasks, 1, TaskChange(status="done", note="by hand"), LEAD)

    assert (after[1].status, after[2].status) == ("done", "todo")


def test_the_owner_can_reopen_a_cancelled_task(squad: Squad) -> None:
    after = changed(
        squad, board(task(1, status="cancelled")), 1, TaskChange(status="todo"), None
    )

    assert after[1].status == "todo"


def test_an_outsider_cannot_act(squad: Squad) -> None:
    with pytest.raises(SquadError, match="not in squad site"):
        changed(squad, board(task(1)), 1, TaskChange(status="done"), "web:zed")


def test_a_name_is_collapsed_and_checked(squad: Squad) -> None:
    after = changed(squad, board(), None, TaskChange(name="  build \n it  "), None)

    assert after[1].name == "build it"
    with pytest.raises(SquadError, match="needs a name"):
        changed(squad, board(), None, TaskChange(name="   "), None)
    with pytest.raises(SquadError, match="200"):
        changed(squad, board(), None, TaskChange(name="x" * 201), None)


def test_a_description_and_the_notes_have_length_limits(squad: Squad) -> None:
    with pytest.raises(SquadError, match="description"):
        changed(
            squad, board(), None, TaskChange(name="x", description="d" * 8001), None
        )
    tasks = board(task(1, status="in_progress", assignees=(A,)))
    with pytest.raises(SquadError, match="the note is over 300"):
        changed(squad, tasks, 1, TaskChange(note="n" * (NOTE_CHARS + 1)), A)
    long = "r" * RESULT_CHARS
    done = changed(squad, tasks, 1, TaskChange(status="done", note=long), A)
    assert done[1].result == long
    with pytest.raises(SquadError, match="the completion note is over 2000"):
        changed(squad, tasks, 1, TaskChange(status="done", note=long + "r"), A)


def test_live_is_the_assignees_of_a_ready_task_only() -> None:
    assert live(task(1, status="todo", assignees=(A,))) == {A}
    assert live(task(1, status="in_progress", assignees=(A,))) == {A}
    assert live(task(1, status="waiting", assignees=(A,))) == set()
    assert live(task(1, status="done", assignees=(A,))) == set()


@pytest.mark.parametrize(
    "stale",
    [
        {"task_name": "old"},
        {"task_description": "old"},
        {"task_notes": "old"},
        {"task_notes": None},  # it had none when it was shown
        {"task_description": None, "task_notes": None},  # the call has its own
    ],
)
def test_an_assignment_showing_text_that_has_changed_is_refused(
    squad: Squad, stale: dict[str, str | None]
) -> None:
    noted = task(1, description="new", notes=(TaskNote(LEAD, 1.0, "hm"),))
    shown: dict[str, Any] = {**shown_text(squad, noted), **stale}

    with pytest.raises(SquadError, match="changed after it was shown for approval"):
        changed(squad, board(noted), 1, TaskChange(assignees=(A,), **shown), None)


def test_the_shown_notes_name_each_author_and_keep_a_result_no_note_holds(
    squad: Squad,
) -> None:
    long = "n" * RESULT_CHARS
    notes = (TaskNote(None, 1.0, "mine"), TaskNote(LEAD, 2.0, long))
    shown = shown_text(squad, task(1, status="done", result="shipped", notes=notes))

    _head, result, owners, leaders = shown["task_notes"].splitlines()
    assert result == "#1 result: shipped"
    assert owners.startswith("#1 the owner [") and owners.endswith("]: mine")
    assert leaders.startswith("#1 the leader lead [") and leaders.endswith(long)


def test_an_assignment_showing_what_is_stored_passes_and_changes_no_text(
    squad: Squad,
) -> None:
    stored = task(1, description="d" * 8_000, notes=(TaskNote(None, 1.0, "hm"),))
    shown: dict[str, Any] = {**shown_text(squad, stored)}
    change = TaskChange(assignees=(A,), **shown)

    after = changed(squad, board(stored), 1, change, None)

    assert after[1] == replace(stored, assignees=(A,))
