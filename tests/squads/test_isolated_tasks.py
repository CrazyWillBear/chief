"""With members talk off a member sees only its own tasks on the board."""

import pytest

from chief.persistence.store import MessageStore
from chief.squads.service import SquadService
from chief.squads.task_rules import TaskChange
from chief.squads.tasks import TaskBoard
from chief.squads.text import SquadError
from tests.squads.test_board import LEAD, A, B, router
from tests.squads.test_service import manager, told, woken
from tests.squads.test_tasks import site, squads, task_store, tasks

# The fixtures.
__all__ = [
    "manager",
    "router",
    "site",
    "squads",
    "task_store",
    "tasks",
    "told",
    "woken",
]


@pytest.fixture
async def board(site: None, squads: SquadService, tasks: TaskBoard) -> TaskBoard:
    """Two tasks, one per member, and task #2 waits on #1."""
    await tasks.create(LEAD, TaskChange(name="parse", assignees=(A,)))
    await tasks.create(LEAD, TaskChange(name="render", assignees=(B,), depends_on=(1,)))
    await squads.set_members_talk("site", False)
    return tasks


async def test_an_isolated_member_lists_only_its_own_tasks(board: TaskBoard) -> None:
    listing = await board.listing(A)
    assert "parse" in listing
    assert "render" not in listing
    assert "#2" not in listing


async def test_an_isolated_member_cannot_read_another_task_by_number(
    board: TaskBoard,
) -> None:
    with pytest.raises(SquadError, match="there is no task #2"):
        await board.listing(A, 2)


async def test_an_isolated_member_cannot_change_another_task(board: TaskBoard) -> None:
    with pytest.raises(SquadError, match="there is no task #2"):
        await board.update(A, 2, TaskChange(status="in_progress"))


async def test_a_member_done_task_result_does_not_reach_its_sibling(
    board: TaskBoard, store: MessageStore
) -> None:
    await board.update(A, 1, TaskChange(status="done", note="secret result"))
    mail = " ".join(row.text for row in await store.unread_mail(B))
    assert "render" in mail
    assert "secret result" not in mail
    assert "Results of what" not in mail


async def test_a_member_reply_does_not_name_a_sibling_woken_by_its_change(
    board: TaskBoard,
) -> None:
    reply = await board.update(A, 1, TaskChange(status="done", note="ok"))
    assert "woken" not in reply
    assert "#2" not in reply


async def test_a_session_that_talks_still_lists_every_task(
    board: TaskBoard, squads: SquadService
) -> None:
    await squads.set_members_talk("site", True)
    listing = await board.listing(A)
    assert "render" in listing


@pytest.fixture
async def shared(site: None, squads: SquadService, tasks: TaskBoard) -> TaskBoard:
    """One task on both members, noted and then finished by ``B``."""
    await tasks.create(LEAD, TaskChange(name="ship", assignees=(A, B)))
    await tasks.update(B, 1, TaskChange(status="in_progress", note="psst from b"))
    await tasks.update(LEAD, 1, TaskChange(note="from the leader"))
    await squads.set_members_talk("site", False)
    return tasks


async def test_a_shared_task_shows_an_isolated_member_nothing_of_the_other(
    shared: TaskBoard, squads: SquadService
) -> None:
    [squad] = await squads.all()
    seen = (
        await shared.listing(A),
        await shared.listing(A, 1),
        await squads.open_tasks(A),
    )
    for text in seen:
        assert "ship" in text
        assert "psst" not in text and "(a, b)" not in text
    assert "from the leader" in seen[1] and "from the leader" in seen[2]
    assert "psst from b" in await shared.listing(LEAD, 1)


async def test_a_shared_task_finished_by_the_other_shows_no_result(
    shared: TaskBoard,
) -> None:
    await shared.update(B, 1, TaskChange(status="done", note="b's result"))
    assert "b's result" not in await shared.listing(A, 1)
    assert "b's result" in await shared.listing(B, 1)


async def test_the_mail_that_wakes_an_isolated_assignee_names_no_other(
    site: None, squads: SquadService, tasks: TaskBoard, store: MessageStore
) -> None:
    await squads.set_members_talk("site", False)
    reply = await tasks.create(LEAD, TaskChange(name="ship", assignees=(A, B)))
    assert "a, b" in reply  # the leader is told whom it woke
    mail = " ".join(row.text for row in await store.unread_mail(A))
    assert "ship" in mail and "Assigned to" not in mail
