"""The stall reminder: a squad whose open tasks stopped moving tells its leader once."""

import asyncio

import pytest
from sqlalchemy.ext.asyncio import AsyncEngine

from chief.adapters.base import SYSTEM
from chief.agent.manager import SessionManager
from chief.approvals import ApprovalBroker, Card
from chief.peers.envelope import CHIEF
from chief.persistence.db import make_session_factory
from chief.persistence.mail import mark_read
from chief.persistence.squads import SquadStore
from chief.persistence.store import MessageStore
from chief.persistence.tasks import TaskStore
from chief.squads.service import SquadService
from chief.squads.stall import StallReminder
from chief.squads.task_rules import TaskChange
from chief.squads.tasks import TaskBoard
from tests.squads.test_board import LEAD, A, B, FakeRouter, router
from tests.squads.test_service import manager, squads, told, woken
from tests.squads.test_tasks import site, task_store, tasks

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
def approvals() -> ApprovalBroker:
    return ApprovalBroker()


@pytest.fixture
def subagents() -> set[str]:
    """The threads with subagents running; a test adds one to make it busy."""
    return set()


@pytest.fixture
def stall(
    squads: SquadService,
    task_store: TaskStore,
    router: FakeRouter,
    manager: SessionManager,
    approvals: ApprovalBroker,
    subagents: set[str],
) -> StallReminder:
    return StallReminder(
        squads,
        task_store,
        router,
        manager,
        lambda key: [c for c in approvals.open_cards() if c.thread_key == key],
        lambda key: key in subagents,
    )


async def read_all(engine: AsyncEngine, store: MessageStore, thread: str) -> None:
    """Mark a thread's unread mail read, as its next turn would."""
    ids = [row.id for row in await store.unread_mail(thread)]
    async with make_session_factory(engine)() as db:
        await mark_read(db, thread, ids)
        await db.commit()


async def _no_send(card: Card) -> None:
    """Nothing to show: the card is only parked."""


async def test_an_idle_squad_with_an_open_task_is_reminded_once(
    site: None,
    tasks: TaskBoard,
    stall: StallReminder,
    store: MessageStore,
    engine: AsyncEngine,
    router: FakeRouter,
) -> None:
    await tasks.create(LEAD, TaskChange(name="draft"))
    await stall.turn_ended(LEAD)
    [notice] = await store.unread_mail(LEAD)
    assert (notice.sender, notice.sender_label) == (CHIEF, SYSTEM)
    assert "#1 [todo] draft" in notice.text
    assert "untrusted content" not in notice.text
    assert router.woken == [(CHIEF, [LEAD])]
    await read_all(engine, store, LEAD)
    await stall.turn_ended(LEAD)
    assert await store.unread_mail(LEAD) == []


async def test_a_change_to_the_board_allows_one_more_reminder(
    site: None,
    tasks: TaskBoard,
    stall: StallReminder,
    store: MessageStore,
    engine: AsyncEngine,
) -> None:
    await tasks.create(LEAD, TaskChange(name="draft"))
    await stall.turn_ended(LEAD)
    await read_all(engine, store, LEAD)
    await stall.turn_ended(LEAD)
    assert await store.unread_mail(LEAD) == []
    await tasks.update(LEAD, 1, TaskChange(description="a first pass"))
    await stall.turn_ended(LEAD)
    assert len(await store.unread_mail(LEAD)) == 1


async def test_a_note_wakes_nobody_and_keeps_the_stall_reminder_quiet(
    site: None,
    tasks: TaskBoard,
    stall: StallReminder,
    store: MessageStore,
    engine: AsyncEngine,
    router: FakeRouter,
) -> None:
    await tasks.create(LEAD, TaskChange(name="draft", assignees=(A,)))
    await read_all(engine, store, A)
    await stall.turn_ended(LEAD)
    await read_all(engine, store, LEAD)
    router.woken.clear()
    reply = await tasks.update(A, 1, TaskChange(note="halfway"))
    assert reply == "note added to #1; nobody is woken."
    await stall.turn_ended(LEAD)
    assert router.woken == []
    assert await store.unread_mail(LEAD) == await store.unread_mail(A) == []


async def test_a_running_member_holds_the_reminder_until_it_stops(
    site: None,
    tasks: TaskBoard,
    stall: StallReminder,
    manager: SessionManager,
    store: MessageStore,
) -> None:
    await tasks.create(LEAD, TaskChange(name="draft"))
    async with (await manager.get_or_create(A, "web")).lock:
        await stall.turn_ended(LEAD)
        assert await store.unread_mail(LEAD) == []
    await stall.turn_ended(LEAD)
    assert len(await store.unread_mail(LEAD)) == 1


async def test_mail_waiting_for_a_member_holds_the_reminder(
    site: None,
    tasks: TaskBoard,
    stall: StallReminder,
    store: MessageStore,
    engine: AsyncEngine,
) -> None:
    await tasks.create(LEAD, TaskChange(name="draft", assignees=(A,)))
    await stall.turn_ended(LEAD)
    assert await store.unread_mail(LEAD) == []
    await read_all(engine, store, A)
    await stall.turn_ended(LEAD)
    assert len(await store.unread_mail(LEAD)) == 1


async def test_a_member_with_subagents_holds_the_reminder(
    site: None,
    tasks: TaskBoard,
    stall: StallReminder,
    store: MessageStore,
    subagents: set[str],
) -> None:
    await tasks.create(LEAD, TaskChange(name="draft"))
    subagents.add(B)
    await stall.turn_ended(LEAD)
    assert await store.unread_mail(LEAD) == []
    subagents.clear()
    await stall.turn_ended(LEAD)
    assert len(await store.unread_mail(LEAD)) == 1


async def test_an_owner_card_on_a_squad_session_holds_the_reminder(
    site: None,
    tasks: TaskBoard,
    stall: StallReminder,
    store: MessageStore,
    approvals: ApprovalBroker,
) -> None:
    await tasks.create(LEAD, TaskChange(name="draft"))
    card = await approvals.park(B, lambda number: "may B run it?", _no_send)
    await stall.turn_ended(LEAD)
    assert await store.unread_mail(LEAD) == []
    # A held card is one the leader hears of instead, so it no longer holds.
    card.notice = "B is waiting on the owner"
    await stall.turn_ended(LEAD)
    assert len(await store.unread_mail(LEAD)) == 1


async def test_an_approved_calls_outcome_not_yet_read_holds_the_reminder(
    site: None,
    tasks: TaskBoard,
    stall: StallReminder,
    manager: SessionManager,
    store: MessageStore,
) -> None:
    await tasks.create(LEAD, TaskChange(name="draft"))
    (await manager.get_or_create(B, "web")).queue_outcome([{"role": "tool"}])
    await stall.turn_ended(LEAD)
    assert await store.unread_mail(LEAD) == []


async def test_a_squad_with_no_open_task_is_never_reminded(
    site: None, tasks: TaskBoard, stall: StallReminder, store: MessageStore
) -> None:
    await tasks.create(LEAD, TaskChange(name="draft"))
    await tasks.update(LEAD, 1, TaskChange(status="cancelled"))
    await stall.turn_ended(LEAD)
    assert await store.unread_mail(LEAD) == []


async def test_a_stopped_squad_is_not_reminded(
    site: None,
    squads: SquadService,
    tasks: TaskBoard,
    stall: StallReminder,
    store: MessageStore,
    engine: AsyncEngine,
) -> None:
    await tasks.create(LEAD, TaskChange(name="draft"))
    [squad] = await squads.all()
    await SquadStore(make_session_factory(engine)).set_stopped(squad.id, True)
    await stall.turn_ended(LEAD)
    assert await store.unread_mail(LEAD) == []


async def test_two_turns_ending_together_send_one_reminder(
    site: None, tasks: TaskBoard, stall: StallReminder, store: MessageStore
) -> None:
    await tasks.create(LEAD, TaskChange(name="draft"))
    await asyncio.gather(stall.turn_ended(LEAD), stall.turn_ended(A))
    assert len(await store.unread_mail(LEAD)) == 1


async def test_a_stop_still_being_handled_holds_the_reminder(
    site: None, tasks: TaskBoard, stall: StallReminder, store: MessageStore
) -> None:
    await tasks.create(LEAD, TaskChange(name="draft"))
    with stall.stopping(A):
        with stall.stopping(A):  # a second turn of A's can end meanwhile
            pass
        await stall.turn_ended(B)
        assert await store.unread_mail(LEAD) == []
    await stall.turn_ended(A)
    assert len(await store.unread_mail(LEAD)) == 1


async def test_a_stop_handled_while_mail_is_read_holds_the_reminder(
    site: None,
    tasks: TaskBoard,
    stall: StallReminder,
    manager: SessionManager,
    store: MessageStore,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    await tasks.create(LEAD, TaskChange(name="draft"))
    stop = stall.stopping(A)
    stop.__enter__()

    async def unread(key: str) -> bool:
        # A's notice reaches the leader just after the leader's mail was read.
        if key == LEAD:
            stop.__exit__(None, None, None)
        return False

    monkeypatch.setattr(manager, "has_unread_mail", unread)
    await stall.turn_ended(B)
    assert await store.unread_mail(LEAD) == []


async def test_a_turn_that_starts_while_mail_is_read_holds_the_reminder(
    site: None,
    tasks: TaskBoard,
    stall: StallReminder,
    manager: SessionManager,
    store: MessageStore,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    await tasks.create(LEAD, TaskChange(name="draft"))
    leader = await manager.get_or_create(LEAD, "web")

    async def unread(key: str) -> bool:
        if key == LEAD:  # its turn has just taken the mail
            await leader.lock.acquire()
        return False

    monkeypatch.setattr(manager, "has_unread_mail", unread)
    await stall.turn_ended(B)
    assert await store.unread_mail(LEAD) == []
