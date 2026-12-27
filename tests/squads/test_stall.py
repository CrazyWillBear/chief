"""The stall reminder: a squad whose open tasks stopped moving tells its leader once."""

import pytest
from sqlalchemy.ext.asyncio import AsyncEngine

from chief.adapters.base import SYSTEM
from chief.agent.manager import SessionManager
from chief.approvals import ApprovalBroker, Card
from chief.persistence.db import make_session_factory
from chief.persistence.mail import mark_read
from chief.persistence.squads import SquadStore
from chief.persistence.store import MessageStore
from chief.persistence.tasks import TaskStore
from chief.squads.service import SquadService
from chief.squads.stall import StallReminder
from chief.squads.task_rules import TaskChange
from chief.squads.tasks import TaskBoard
from chief.squads.text import CHIEF
from tests.squads.test_board import LEAD, A, B, FakeRouter, router
from tests.squads.test_service import Told, make_service, manager, squads, told, woken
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
        approvals,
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
    manager: SessionManager,
    store: MessageStore,
    engine: AsyncEngine,
    router: FakeRouter,
) -> None:
    await tasks.create(LEAD, TaskChange(name="draft"))
    # The turn that ends still holds its own lock while the reminder checks.
    async with (await manager.get_or_create(LEAD, "web")).lock:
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
    site: None,
    tasks: TaskBoard,
    manager: SessionManager,
    store: MessageStore,
    engine: AsyncEngine,
    task_store: TaskStore,
    router: FakeRouter,
    approvals: ApprovalBroker,
    told: Told,
) -> None:
    await tasks.create(LEAD, TaskChange(name="draft"))
    member_turn_ends = [True]

    async def end_member_turn(squad_keys: set[str]) -> None:
        # The squad's change lock runs this as the leader's check exits, so the
        # member's turn ends while the leader's turn still holds its lock.
        if member_turn_ends:
            member_turn_ends.clear()
            await reminder.turn_ended(A)

    reminder = StallReminder(
        make_service(engine, manager, told, [], on_change=end_member_turn),
        task_store,
        router,
        manager,
        approvals,
        lambda key: False,
    )
    leader = await manager.get_or_create(LEAD, "web")
    member = await manager.get_or_create(A, "web")
    async with leader.lock, member.lock:
        await reminder.turn_ended(LEAD)
    assert len(await store.unread_mail(LEAD)) == 1
