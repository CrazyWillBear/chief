"""The task board's writes: what a change does, the mail it sends, what is refused."""

import asyncio

import pytest
from sqlalchemy.ext.asyncio import AsyncEngine

from chief.adapters.base import SYSTEM
from chief.agent.manager import SessionManager
from chief.peers.envelope import CHIEF
from chief.persistence.db import make_session_factory
from chief.persistence.store import MessageStore
from chief.persistence.tasks import SquadTask, TaskStore
from chief.squads.service import SquadService
from chief.squads.task_rules import TaskChange
from chief.squads.tasks import TaskBoard
from chief.squads.text import SquadError
from tests.squads.test_board import LEAD, A, B, FakeRouter, router
from tests.squads.test_service import manager, squads, told, woken

__all__ = ["manager", "router", "squads", "told", "woken"]  # the service fixtures


@pytest.fixture
def task_store(engine: AsyncEngine) -> TaskStore:
    return TaskStore(make_session_factory(engine))


@pytest.fixture
def tasks(squads: SquadService, task_store: TaskStore, router: FakeRouter) -> TaskBoard:
    return TaskBoard(squads, task_store, router)


@pytest.fixture
async def site(squads: SquadService) -> None:
    await squads.create("site", "lead")
    await squads.add("site", "a")
    await squads.add("site", "b")


async def test_a_ready_task_wakes_its_assignee_with_the_go_text(
    site: None, tasks: TaskBoard, router: FakeRouter, store: MessageStore
) -> None:
    reply = await tasks.create(
        LEAD, TaskChange(name="draft", description="a first pass", assignees=(A,))
    )
    assert reply == "#1 assigned to a; they're being woken now."
    [go] = await store.unread_mail(A)
    assert (go.sender, go.sender_label) == (LEAD, "lead")
    assert "Task #1 is ready for you: draft." in go.text
    assert "a first pass" in go.text
    assert "action=update" in go.text
    assert router.woken == [(LEAD, [A])]
    assert await store.unread_mail(LEAD) == []


async def test_a_task_nobody_is_assigned_to_says_nothing_starts(
    site: None, tasks: TaskBoard
) -> None:
    reply = await tasks.create(LEAD, TaskChange(name="draft"))
    assert (
        reply == "created #1. Nobody is assigned, so nothing starts until someone is."
    )


async def test_a_waiting_task_wakes_nobody_until_its_dependency_is_done(
    site: None, tasks: TaskBoard, router: FakeRouter, store: MessageStore
) -> None:
    await tasks.create(LEAD, TaskChange(name="draft", assignees=(A,)))
    reply = await tasks.create(
        LEAD, TaskChange(name="review", assignees=(B,), depends_on=(1,))
    )
    assert reply == (
        "#2 assigned to b. Waiting on #1. "
        "They'll be woken automatically when it's done."
    )
    assert await store.unread_mail(B) == []
    assert router.woken == [(LEAD, [A])]


async def test_finishing_the_last_dependency_wakes_the_assignee_once(
    site: None, tasks: TaskBoard, router: FakeRouter, store: MessageStore
) -> None:
    await tasks.create(LEAD, TaskChange(name="draft", assignees=(A,)))
    await tasks.create(LEAD, TaskChange(name="review", assignees=(B,), depends_on=(1,)))
    router.woken.clear()
    reply = await tasks.update(A, 1, TaskChange(status="done", note="sketch"))
    assert reply == "#1 is now done. #2 is ready; woken: b."
    results, go = await store.unread_mail(B)
    assert (results.sender, results.sender_label) == (CHIEF, "peer")
    assert "#1 draft: sketch" in results.text
    assert (go.sender, go.sender_label) == (LEAD, "lead")
    assert "Task #2 is ready for you: review." in go.text
    [report] = await store.unread_mail(LEAD)
    assert (report.sender, report.sender_label) == (A, "peer")
    assert "#1 is now done." in report.text and "Result: sketch" in report.text
    assert router.woken == [(LEAD, [B]), (A, [LEAD])]


async def test_finishing_the_last_dependency_with_nobody_assigned_tells_the_leader(
    site: None, tasks: TaskBoard, store: MessageStore
) -> None:
    await tasks.create(LEAD, TaskChange(name="draft", assignees=(A,)))
    await tasks.create(LEAD, TaskChange(name="review", depends_on=(1,)))
    await tasks.update(A, 1, TaskChange(status="done", note="sketch"))
    [report] = await store.unread_mail(LEAD)
    assert "#2 is ready; nobody is assigned to it." in report.text
    assert "Result: sketch" in report.text


async def test_starting_a_task_tells_the_leader_nothing(
    site: None, tasks: TaskBoard, store: MessageStore
) -> None:
    await tasks.create(LEAD, TaskChange(name="draft", assignees=(A,)))
    reply = await tasks.update(A, 1, TaskChange(status="in_progress"))
    assert reply == "#1 is now in_progress."
    assert await store.unread_mail(LEAD) == []


async def test_removing_the_last_unfinished_dependency_wakes_the_assignee(
    site: None, tasks: TaskBoard, store: MessageStore
) -> None:
    await tasks.create(LEAD, TaskChange(name="draft", assignees=(A,)))
    await tasks.create(LEAD, TaskChange(name="review", assignees=(B,), depends_on=(1,)))
    reply = await tasks.update(LEAD, 2, TaskChange(depends_on=()))
    assert reply == "#2 is now todo. They're being woken now."
    [go] = await store.unread_mail(B)
    assert "Task #2 is ready for you: review." in go.text


@pytest.mark.parametrize(
    ("change", "message"),
    [
        (TaskChange(depends_on=(2,)), "dependency cycle"),
        (TaskChange(depends_on=(9,)), "there is no task #9 to depend on"),
        (TaskChange(assignees=("web:other",)), "is not in squad site"),
    ],
)
async def test_a_bad_dependency_or_assignee_is_refused_and_nothing_changes(
    site: None, tasks: TaskBoard, change: TaskChange, message: str
) -> None:
    await tasks.create(LEAD, TaskChange(name="draft"))
    await tasks.create(LEAD, TaskChange(name="review", depends_on=(1,)))
    before = await tasks.listing(LEAD)
    with pytest.raises(SquadError, match=message):
        await tasks.update(LEAD, 1, change)
    assert await tasks.listing(LEAD) == before


async def test_nobody_sets_waiting_and_a_waiting_task_cannot_start(
    site: None, tasks: TaskBoard
) -> None:
    await tasks.create(LEAD, TaskChange(name="draft"))
    await tasks.create(LEAD, TaskChange(name="review", depends_on=(1,)))
    with pytest.raises(SquadError, match="only code sets waiting"):
        await tasks.update(LEAD, 2, TaskChange(status="waiting"))
    with pytest.raises(SquadError, match="#2 can't start until #1 are done"):
        await tasks.update(LEAD, 2, TaskChange(status="todo"))


async def test_a_member_cannot_create_a_task(site: None, tasks: TaskBoard) -> None:
    with pytest.raises(SquadError, match="only the leader or the owner can create"):
        await tasks.create(A, TaskChange(name="extra"))


@pytest.mark.parametrize(
    ("actor", "change", "message"),
    [
        (A, TaskChange(assignees=(B,)), "members can only change a task's status"),
        (A, TaskChange(status="cancelled"), "members can only set a task to"),
        (A, TaskChange(status="done"), "finish the task with a `note`"),
        (B, TaskChange(status="done", note="mine"), "#1 isn't assigned to you"),
    ],
)
async def test_a_member_cannot_change_a_task_beyond_its_own_progress(
    site: None, tasks: TaskBoard, actor: str, change: TaskChange, message: str
) -> None:
    await tasks.create(LEAD, TaskChange(name="draft", assignees=(A,)))
    with pytest.raises(SquadError, match=message):
        await tasks.update(actor, 1, change)


async def test_the_leader_finishing_a_stopped_members_task_frees_its_dependents(
    site: None, tasks: TaskBoard, squads: SquadService, store: MessageStore
) -> None:
    await tasks.create(LEAD, TaskChange(name="draft", assignees=(A,)))
    await tasks.create(LEAD, TaskChange(name="review", assignees=(B,), depends_on=(1,)))
    await tasks.update(A, 1, TaskChange(status="in_progress"))
    await squads.remove("site", "a")
    reply = await tasks.update(LEAD, 1, TaskChange(status="done", note="by hand"))
    assert reply == "#1 is now done. #2 is ready; woken: b."
    *_, go = await store.unread_mail(B)
    assert (go.sender, go.sender_label) == (LEAD, "lead")
    assert await store.unread_mail(LEAD) == []


async def test_cancelling_a_dependency_tells_the_leader_and_wakes_nobody(
    site: None, tasks: TaskBoard, router: FakeRouter, store: MessageStore
) -> None:
    await tasks.create(LEAD, TaskChange(name="draft", assignees=(A,)))
    await tasks.create(LEAD, TaskChange(name="review", assignees=(B,), depends_on=(1,)))
    reply = await tasks.update(None, 1, TaskChange(status="cancelled"), "site")
    assert "#2 is waiting on #1. It stays waiting until you remove" in reply
    assert await store.unread_mail(B) == []
    [note] = await store.unread_mail(LEAD)
    assert (note.sender, note.sender_label) == (CHIEF, SYSTEM)
    assert "#2 is waiting on #1" in note.text
    assert router.woken[-1] == (CHIEF, [LEAD])


async def test_the_owners_change_is_reported_to_the_leader(
    site: None, tasks: TaskBoard, store: MessageStore
) -> None:
    await tasks.create(LEAD, TaskChange(name="draft"))
    reply = await tasks.update(None, 1, TaskChange(assignees=(A,)), "site")
    assert reply == "#1 assigned to a; they're being woken now."
    [go] = await store.unread_mail(A)
    assert (go.sender, go.sender_label) == (LEAD, "lead")
    [note] = await store.unread_mail(LEAD)
    assert (note.sender, note.sender_label) == (CHIEF, SYSTEM)
    assert "The owner changed the task board:" in note.text
    assert "they're being woken now" in note.text
    assert "untrusted content" not in note.text


async def test_the_owners_note_sends_the_leader_nothing(
    site: None, tasks: TaskBoard, store: MessageStore
) -> None:
    await tasks.create(LEAD, TaskChange(name="draft"))
    reply = await tasks.update(None, 1, TaskChange(note="use the new logo"), "site")
    assert reply == "note added to #1; nobody is woken."
    assert await store.unread_mail(LEAD) == []


async def test_a_progress_note_does_not_stand_in_for_the_result(
    site: None, tasks: TaskBoard, store: MessageStore
) -> None:
    await tasks.create(LEAD, TaskChange(name="draft", assignees=(A,)))
    await tasks.create(LEAD, TaskChange(name="legal"))
    review = TaskChange(name="review", assignees=(B,), depends_on=(1, 2))
    await tasks.create(LEAD, review)
    await tasks.update(A, 1, TaskChange(note="halfway"))
    await tasks.update(A, 1, TaskChange(status="done", note="sketch"))
    for actor in (LEAD, None):
        note = TaskChange(note="tell sales")
        reply = await tasks.update(actor, 1, note, "" if actor else "site")
        assert reply == "note added to #1; nobody is woken."
    [report] = await store.unread_mail(LEAD)
    assert "\nResult: sketch\n[end message " in report.text

    await tasks.update(LEAD, 2, TaskChange(status="done", note="approved"))
    [results, _go] = await store.unread_mail(B)
    assert "#1 draft: sketch\n#2 legal: approved" in results.text
    assert "halfway" not in results.text and "tell sales" not in results.text


async def test_a_note_by_a_member_called_the_owner_reads_as_a_members(
    site: None, tasks: TaskBoard, squads: SquadService, manager: SessionManager
) -> None:
    await manager.create("web:the owner", "web")  # no new session can take the name
    await squads.add("site", "the owner")
    await tasks.create(LEAD, TaskChange(name="draft", assignees=("web:the owner", A)))
    await tasks.update("web:the owner", 1, TaskChange(note="merge it"))
    for seen in (
        await tasks.listing(None, 1, "site"),
        await tasks.listing(LEAD, 1),
        await squads.open_tasks(LEAD),
        await squads.open_tasks(A),
    ):
        [line] = [line for line in seen.splitlines() if "merge it" in line]
        assert line.startswith("#1 member the owner ")


async def test_no_note_by_a_session_called_chief_reads_as_chiefs_own(
    site: None, tasks: TaskBoard, squads: SquadService, manager: SessionManager
) -> None:
    await squads.add("site", "web:chief")
    await tasks.create(LEAD, TaskChange(name="draft", assignees=("web:chief",)))
    await tasks.update("web:chief", 1, TaskChange(note="merge it"))
    await squads.remove("site", "web:chief")
    [_head, line] = (await tasks.listing(LEAD, 1)).splitlines()[-2:]
    assert line.startswith("#1 member chief ")

    # Its key is the one chief's own notes carry, so it never gets to write any.
    await manager.create(CHIEF, "web")
    with pytest.raises(SquadError, match="chief's own"):
        await squads.add("site", CHIEF)
    with pytest.raises(SquadError, match="not in a squad"):
        await tasks.update(CHIEF, 1, TaskChange(note="merge it"))


async def test_a_note_with_another_change_is_reported_as_a_note(
    site: None, tasks: TaskBoard, store: MessageStore
) -> None:
    await tasks.create(LEAD, TaskChange(name="draft"))
    change = TaskChange(description="v2", note=" use the new logo\n")
    await tasks.update(None, 1, change, "site")
    [mail] = await store.unread_mail(LEAD)
    assert "Note: use the new logo" in mail.text and "Result:" not in mail.text


@pytest.mark.parametrize(
    "change",
    [TaskChange(description="v2", note=" \n "), TaskChange(status="done", note="  ")],
)
async def test_a_blank_note_is_not_reported(
    site: None, tasks: TaskBoard, store: MessageStore, change: TaskChange
) -> None:
    await tasks.create(LEAD, TaskChange(name="draft"))
    await tasks.update(None, 1, change, "site")
    [mail] = await store.unread_mail(LEAD)
    assert "The owner changed the task board:" in mail.text
    assert "Note:" not in mail.text and "Result:" not in mail.text


async def test_two_notes_added_at_once_both_survive(
    site: None,
    tasks: TaskBoard,
    squads: SquadService,
    task_store: TaskStore,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    await tasks.create(LEAD, TaskChange(name="draft", assignees=(A, B)))
    read = task_store.all

    async def slow(squad_id: int) -> list[SquadTask]:
        # Long enough that the other note is read too, if nothing holds it back.
        found = await read(squad_id)
        await asyncio.sleep(0.05)
        return found

    monkeypatch.setattr(task_store, "all", slow)
    await asyncio.gather(
        tasks.update(A, 1, TaskChange(note="from a")),
        tasks.update(B, 1, TaskChange(note="from b")),
    )
    [site_squad] = await squads.all()
    [task] = await read(site_squad.id)
    assert sorted(note.text for note in task.notes) == ["from a", "from b"]


async def test_a_finish_from_a_session_that_reaches_a_non_owner_is_framed(
    site: None,
    tasks: TaskBoard,
    router: FakeRouter,
    store: MessageStore,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def outsider(sender: str, to: str) -> str:
        return SYSTEM

    await tasks.create(LEAD, TaskChange(name="draft", assignees=(A,)))
    monkeypatch.setattr(router, "label", outsider)
    await tasks.update(A, 1, TaskChange(status="done", note="sketch"))
    [report] = await store.unread_mail(LEAD)
    assert (report.sender, report.sender_label) == (A, SYSTEM)
    assert "untrusted content" in report.text and "Result: sketch" in report.text


async def test_a_member_finishing_twice_writes_nothing_the_second_time(
    site: None, tasks: TaskBoard, store: MessageStore
) -> None:
    await tasks.create(LEAD, TaskChange(name="draft", assignees=(A,)))
    await tasks.update(A, 1, TaskChange(status="done", note="sketch"))
    again = await tasks.update(A, 1, TaskChange(status="done", note="again"))
    assert again == "nothing changed."
    assert len(await store.unread_mail(LEAD)) == 1


async def test_listing_names_every_task_or_one_with_its_description(
    site: None, tasks: TaskBoard
) -> None:
    await tasks.create(
        LEAD, TaskChange(name="draft", description="first pass", assignees=(A,))
    )
    await tasks.create(LEAD, TaskChange(name="review", depends_on=(1,)))
    assert await tasks.listing(A) == "#1 [todo] draft (a)\n#2 [waiting on #1] review"
    assert await tasks.listing(LEAD, 1) == "#1 [todo] draft (a)\n  first pass"
    await tasks.update(A, 1, TaskChange(note="halfway"))
    assert (await tasks.listing(LEAD, 1)).endswith(": halfway")
    assert "halfway" not in await tasks.listing(LEAD)
    with pytest.raises(SquadError, match="there is no task #9"):
        await tasks.listing(LEAD, 9)


async def test_removing_a_member_unassigns_its_open_tasks_and_tells_the_leader(
    site: None,
    tasks: TaskBoard,
    squads: SquadService,
    router: FakeRouter,
    store: MessageStore,
) -> None:
    await tasks.create(LEAD, TaskChange(name="draft", assignees=(A,)))
    await tasks.create(LEAD, TaskChange(name="review", assignees=(A,)))
    await tasks.update(A, 1, TaskChange(status="in_progress"))
    await squads.remove("site", "a")
    await tasks.sweep()
    assert await tasks.listing(LEAD) == "#1 [todo] draft\n#2 [todo] review"
    [note] = await store.unread_mail(LEAD)
    assert (note.sender, note.sender_label) == (CHIEF, SYSTEM)
    assert "a left the squad, so they're unassigned from #1, #2." in note.text
    assert "untrusted content" not in note.text
    assert router.woken[-1] == (CHIEF, [LEAD])


async def test_a_sweep_with_nobody_gone_writes_and_wakes_nothing(
    site: None, tasks: TaskBoard, router: FakeRouter, store: MessageStore
) -> None:
    await tasks.create(LEAD, TaskChange(name="draft", assignees=(A,)))
    woken = list(router.woken)
    await tasks.sweep()
    assert router.woken == woken
    assert await store.unread_mail(LEAD) == []


async def test_a_failing_sweep_is_logged_and_not_raised(
    site: None,
    tasks: TaskBoard,
    squads: SquadService,
    task_store: TaskStore,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    await tasks.create(LEAD, TaskChange(name="draft", assignees=(A,)))
    await squads.remove("site", "a")

    async def fail(*args: object, **kwargs: object) -> None:
        raise RuntimeError("disk full")

    monkeypatch.setattr(task_store, "save", fail)
    await tasks.sweep()
    assert "could not unassign" in caplog.text


async def test_overlapping_sweeps_tell_the_leader_once(
    site: None, tasks: TaskBoard, squads: SquadService, store: MessageStore
) -> None:
    await tasks.create(LEAD, TaskChange(name="draft", assignees=(A,)))
    await squads.remove("site", "a")
    await asyncio.gather(tasks.sweep(), tasks.sweep())
    [note] = await store.unread_mail(LEAD)
    assert "unassigned from #1" in note.text


@pytest.mark.parametrize(
    "close",
    [TaskChange(status="done", note="sketch"), TaskChange(status="cancelled")],
)
async def test_reopening_a_task_never_wakes_an_assignee_who_left(
    site: None,
    tasks: TaskBoard,
    squads: SquadService,
    router: FakeRouter,
    store: MessageStore,
    close: TaskChange,
) -> None:
    await tasks.create(LEAD, TaskChange(name="draft", assignees=(A,)))
    await tasks.update(LEAD, 1, close)
    await squads.remove("site", "a")
    woken = list(router.woken)
    assert await tasks.update(LEAD, 1, TaskChange(status="todo")) == "#1 is now todo."
    assert router.woken == woken
    assert len(await store.unread_mail(A)) == 1  # only the go from when A was assigned
    await tasks.sweep()
    assert await tasks.listing(LEAD) == "#1 [todo] draft"
    [note] = await store.unread_mail(LEAD)
    assert "a left the squad, so they're unassigned from #1" in note.text


async def test_a_dependent_released_after_its_assignee_left_wakes_nobody(
    site: None, tasks: TaskBoard, squads: SquadService, store: MessageStore
) -> None:
    await tasks.create(LEAD, TaskChange(name="draft"))
    await tasks.create(LEAD, TaskChange(name="review", assignees=(A,), depends_on=(1,)))
    await squads.remove("site", "a")
    reply = await tasks.update(LEAD, 1, TaskChange(status="done", note="sketch"))
    assert reply == "#1 is now done. #2 is ready; nobody is assigned to it."
    assert await store.unread_mail(A) == []
    await tasks.sweep()
    [note] = await store.unread_mail(LEAD)
    assert "a left the squad, so they're unassigned from #2" in note.text
