"""The task board's wording: task lines, the mail that wakes, and the replies."""

from typing import Any

import pytest

from chief.persistence.squads import Squad
from chief.persistence.tasks import SquadTask
from chief.persistence.worktrees import Worktree
from chief.squads.task_text import (
    branches_of,
    go_text,
    open_section,
    outcome,
    results_text,
    task_detail,
    task_line,
)

LEAD = "web:lead"
A, B = "web:a", "web:b"
FRONTEND = "web:frontend"


@pytest.fixture
def squad() -> Squad:
    return Squad(
        id=1,
        name="site",
        leader=LEAD,
        leader_made=False,
        key="1@x",
        members={A: False, B: False, FRONTEND: False},
    )


def task(number: int, **fields: Any) -> SquadTask:
    fields.setdefault("name", f"t{number}")
    return SquadTask(number=number, **fields)


def board(*tasks: SquadTask) -> dict[int, SquadTask]:
    return {t.number: t for t in tasks}


def worktree(thread: str) -> Worktree:
    name = thread.split(":")[1]
    return Worktree(
        thread_key=thread,
        squad_key="1@x",
        leader=LEAD,
        repo="/repo",
        path=f"/inst/worktrees/site/{name}",
        branch=f"squad/site/{name}",
    )


def test_a_waiting_task_line_names_what_it_waits_on() -> None:
    tasks = board(
        task(9, status="in_progress"), task(12, status="waiting", depends_on=(9,))
    )

    assert task_line(tasks[12], tasks) == "#12 [waiting on #9] t12"


def test_a_task_line_names_its_status_and_assignees() -> None:
    tasks = board(task(1, status="todo", assignees=(A, FRONTEND)))

    assert task_line(tasks[1], tasks) == "#1 [todo] t1 (a, frontend)"


def test_a_task_detail_adds_its_description_under_its_line() -> None:
    tasks = board(task(1, status="todo", description="Build the page."))

    assert task_detail(tasks[1], tasks) == "#1 [todo] t1\n  Build the page."


def test_go_text_carries_the_task_and_no_results() -> None:
    dep = task(9, status="done", name="schema", result="SECRET")
    tasks = board(
        dep,
        task(
            12,
            status="todo",
            name="page",
            description="Make it.",
            depends_on=(9,),
            assignees=(A, B),
        ),
    )

    text = go_text(tasks[12], temporary=False)

    assert "#12" in text and "page" in text and "Make it." in text
    assert "a, b" in text and "any one of you" in text
    assert "status=done, and a note saying" in text
    assert "SECRET" not in text


def test_go_text_lets_a_member_without_squad_task_report_by_message() -> None:
    text = go_text(task(7, status="todo", assignees=(A,)), temporary=False)

    fallback = (
        "without squad_task, send your leader one send_msg saying what it ended with"
    )
    assert fallback in text


def test_go_text_tells_a_temporary_member_when_to_finish_and_when_to_set_done() -> None:
    text = go_text(task(7, status="todo", assignees=(A,)), temporary=True)

    finish, others = text.split("If you have other open tasks, ")
    assert "call finish with the result" in finish and "status=done" not in finish
    assert "squad_task: action=update, number=7, status=done, and a note" in others
    assert "finish closes all your open tasks" in others


def test_results_text_lists_each_dependency_with_its_result() -> None:
    tasks = board(
        task(9, status="done", name="schema", result="tables made"),
        task(10, status="done", name="api", result=""),
        task(12, status="todo", depends_on=(9, 10)),
    )

    assert results_text(tasks[12], tasks) == (
        "Results of what #12 waited on:\n#9 schema: tables made\n"
        "#10 api: no completion note"
    )


def test_results_text_names_the_branch_recorded_once_its_assignee_has_left() -> None:
    # The assignee is gone from the squad, so no worktree is left to name it from.
    tasks = board(
        task(
            9,
            status="done",
            name="schema",
            result="tables made",
            assignees=(A,),
            branches=("squad/site/a",),
        ),
        task(12, status="todo", depends_on=(9,)),
    )

    assert results_text(tasks[12], tasks) == (
        "Results of what #12 waited on:\n#9 schema (branch squad/site/a; if it no "
        "longer exists, it was already merged or had no commits): tables made"
    )


def test_results_text_joins_the_branches_of_two_assignees() -> None:
    tasks = board(
        task(
            9,
            status="done",
            name="schema",
            result="made",
            assignees=(A, B),
            branches=("squad/site/a", "squad/site/b"),
        ),
        task(12, status="todo", depends_on=(9,)),
    )

    assert results_text(tasks[12], tasks) == (
        "Results of what #12 waited on:\n"
        "#9 schema (branches squad/site/a, squad/site/b; if one no longer exists, it "
        "was already merged or had no commits): made"
    )


def test_results_text_adds_no_branch_when_none_was_recorded() -> None:
    tasks = board(
        task(9, status="done", name="schema", result="made", assignees=(A,)),
        task(12, status="todo", depends_on=(9,)),
    )

    assert results_text(tasks[12], tasks) == (
        "Results of what #12 waited on:\n#9 schema: made"
    )


def test_results_text_is_empty_without_dependencies() -> None:
    tasks = board(task(1, status="todo"))

    assert results_text(tasks[1], tasks) == ""


def test_branches_of_names_the_worktree_branch_of_each_assignee() -> None:
    dep = task(9, status="done", assignees=(A, B))

    assert branches_of(dep, {A: worktree(A), B: worktree(B)}) == (
        "squad/site/a",
        "squad/site/b",
    )


def test_branches_of_skips_an_assignee_with_no_worktree() -> None:
    dep = task(9, status="done", assignees=(A, B))

    assert branches_of(dep, {A: worktree(A)}) == ("squad/site/a",)


def test_a_task_assigned_ready_says_it_is_being_woken() -> None:
    before = board()
    after = board(task(3, status="todo", assignees=(A,)))

    assert outcome(before, after, 3) == "#3 assigned to a; they're being woken now."


def test_a_task_assigned_while_waiting_says_when_it_is_woken() -> None:
    before = board()
    after = board(
        task(9, status="in_progress"),
        task(12, status="waiting", depends_on=(9,), assignees=(FRONTEND,)),
    )

    assert outcome(before, after, 12) == (
        "#12 assigned to frontend. Waiting on #9. "
        "They'll be woken automatically when it's done."
    )


def test_a_task_created_without_an_assignee_says_nothing_starts() -> None:
    after = board(task(4, status="todo"))

    assert outcome(board(), after, 4) == (
        "created #4. Nobody is assigned, so nothing starts until someone is."
    )


def test_a_waiting_task_without_an_assignee_says_the_leader_is_told() -> None:
    after = board(
        task(9, status="in_progress"), task(4, status="waiting", depends_on=(9,))
    )

    assert outcome(board(), after, 4) == (
        "created #4. Waiting on #9. The leader will be told when it is ready."
    )


def test_finishing_a_dependency_says_who_is_woken_or_that_nobody_is() -> None:
    before = board(
        task(1, status="in_progress"),
        task(2, status="waiting", depends_on=(1,), assignees=(A,)),
        task(3, status="waiting", depends_on=(1,)),
    )
    after = board(
        task(1, status="done", result="ok"),
        task(2, status="todo", depends_on=(1,), assignees=(A,)),
        task(3, status="todo", depends_on=(1,)),
    )

    text = outcome(before, after, 1)

    assert "#2 is ready; woken: a." in text
    assert "#3 is ready; nobody is assigned to it." in text


def test_cancelling_a_dependency_keeps_the_dependent_waiting() -> None:
    before = board(task(1, status="todo"), task(2, status="waiting", depends_on=(1,)))
    after = board(
        task(1, status="cancelled"), task(2, status="waiting", depends_on=(1,))
    )

    assert outcome(before, after, 1) == (
        "#1 is now cancelled. #2 is waiting on #1. "
        "It stays waiting until you remove the dependency on #1 or cancel it."
    )


def test_reopening_a_dependency_sends_dependents_back_to_waiting() -> None:
    before = board(task(1, status="done"), task(2, status="todo", depends_on=(1,)))
    after = board(task(1, status="todo"), task(2, status="waiting", depends_on=(1,)))

    assert "#2 is waiting again on #1." in outcome(before, after, 1)


def test_editing_a_live_task_says_its_assignees_are_not_woken() -> None:
    before = board(task(1, status="todo", assignees=(A,)))
    after = board(task(1, status="todo", assignees=(A,), description="new"))

    assert outcome(before, after, 1) == (
        "#1 updated. Its assignees aren't woken for that; message them."
    )


def test_unassigning_a_task_says_so() -> None:
    before = board(task(1, status="todo", assignees=(A,)))
    after = board(task(1, status="todo"))

    assert outcome(before, after, 1) == "#1 is unassigned."


def test_open_section_gives_the_leader_every_open_task_as_lines(squad: Squad) -> None:
    tasks = board(task(1, status="todo", assignees=(A,)), task(2, status="done"))

    assert (
        open_section(squad, LEAD, tasks)
        == "Open tasks on this squad's board:\n#1 [todo] t1 (a)"
    )


def test_open_section_gives_a_member_only_its_own_open_tasks_with_descriptions(
    squad: Squad,
) -> None:
    tasks = board(
        task(1, status="todo", assignees=(A,), description="Do it."),
        task(2, status="todo", assignees=(B,)),
    )

    assert open_section(squad, A, tasks) == (
        "Open tasks on this squad's board:\n#1 [todo] t1 (a)\n  Do it."
    )


def test_open_section_is_empty_without_open_tasks(squad: Squad) -> None:
    assert open_section(squad, LEAD, board(task(1, status="done"))) == ""
