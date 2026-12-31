"""Finishing a temporary session: what it needs, what it saves and whom it wakes."""

import asyncio
from dataclasses import dataclass, field, replace

import pytest

from chief.agent.tool_names import FINISH
from chief.approvals import Card
from chief.hooks.pretool import CURRENT_TURN, Turn
from chief.persistence.store import MessageStore
from chief.persistence.tasks import TaskNote
from chief.provider.base import ToolCall
from chief.squads.finish_tool import register_finish_tool
from chief.squads.finishing import Finishing
from chief.squads.service import SquadService
from chief.squads.task_notes import RESULT_CHARS
from chief.squads.task_rules import TaskChange
from chief.squads.tasks import TaskBoard
from chief.squads.text import SquadError
from chief.tools import OfferScope, ToolContext, ToolRegistry
from tests.squads.test_board import LEAD, B, FakeRouter, router
from tests.squads.test_service import manager, squads, told, woken
from tests.squads.test_tasks import task_store, tasks

__all__ = ["manager", "router", "squads", "task_store", "tasks", "told", "woken"]

JOB = "web:job"


@dataclass
class World:
    """``site``: web:lead over the temporary web:job and the ordinary web:b."""

    finishing: Finishing
    squads: SquadService
    cards: list[Card] = field(default_factory=list)
    tidied: list[str] = field(default_factory=list)
    tidy_fails: bool = False
    unread: bool = False


@pytest.fixture
async def world(squads: SquadService, router: FakeRouter) -> World:
    async def tidy(thread_key: str) -> None:
        made.tidied.append(thread_key)
        if made.tidy_fails:
            raise RuntimeError("disk full")

    async def unread(thread_key: str) -> bool:
        return made.unread

    finishing = Finishing(
        squads, squads._store, router, lambda _: made.cards, unread, tidy, lambda: 7.0
    )
    made = World(finishing, squads)
    await squads.create("site", "lead")
    await squads._manager.create(JOB, "web")
    [site] = await squads.all()
    await squads._store.add_member(site.id, JOB, made=True, temporary=True)
    await squads.add("site", "b")
    return made


async def test_the_result_is_the_leaders_one_message(
    world: World, tasks: TaskBoard, router: FakeRouter, store: MessageStore
) -> None:
    await tasks.create(LEAD, TaskChange(name="draft", assignees=(JOB,)))
    await tasks.create(LEAD, TaskChange(name="polish", assignees=(JOB, B)))
    router.woken.clear()
    long = "sketch " * RESULT_CHARS
    await world.finishing.finish(JOB, long)
    [report] = await store.unread_mail(LEAD)
    assert (report.sender, report.sender_label) == (JOB, "peer")
    assert long in report.text
    assert "#1 is now done." in report.text and "#2 is now done." in report.text
    assert router.woken == [(JOB, [LEAD])]
    [site] = await world.squads.all()
    board = await world.squads.tasks(site)
    assert [(t.status, t.result) for t in board] == [("done", long[:RESULT_CHARS])] * 2
    assert [t.notes for t in board] == [(TaskNote(JOB, 7.0, long[:RESULT_CHARS]),)] * 2
    [done] = await world.squads._store.finished.all()
    assert (done.thread_key, done.at) == (JOB, 7.0)
    assert world.tidied == [JOB]
    await tasks.sweep()  # nothing is left assigned to it
    assert len(await store.unread_mail(LEAD)) == 1


async def test_finishing_wakes_whoever_waited_on_its_task(
    world: World, tasks: TaskBoard, router: FakeRouter, store: MessageStore
) -> None:
    await tasks.create(LEAD, TaskChange(name="draft", assignees=(JOB,)))
    await tasks.create(LEAD, TaskChange(name="review", assignees=(B,), depends_on=(1,)))
    router.woken.clear()
    await world.finishing.finish(JOB, "sketch")
    results, go = await store.unread_mail(B)
    assert "sketch" in results.text and "Task #2 is ready" in go.text
    assert router.woken == [(LEAD, [B]), (JOB, [LEAD])]


async def test_only_a_temporary_member_finishes_and_only_with_a_result(
    world: World,
) -> None:
    for thread in (B, LEAD, "web:other"):
        with pytest.raises(SquadError, match="only a temporary"):
            await world.finishing.finish(thread, "done")
    with pytest.raises(SquadError, match="needs a result"):
        await world.finishing.finish(JOB, "  ")
    await world.finishing.finish(JOB, "done")
    with pytest.raises(SquadError, match="only a temporary"):
        await world.finishing.finish(JOB, "done")


async def test_open_cards_and_held_calls_hold_the_finish_and_are_named(
    world: World,
) -> None:
    future: asyncio.Future[object] = asyncio.get_running_loop().create_future()
    held = Card(3, JOB, "q", future, notice="held")  # type: ignore[arg-type]
    asked = Card(5, JOB, "q", future)  # type: ignore[arg-type]
    world.cards[:] = [held, asked]
    with pytest.raises(SquadError) as refused:
        await world.finishing.finish(JOB, "done")
    assert "held call #3; waiting for approval #5" in str(refused.value)
    assert JOB in await world.squads.grouped()
    world.cards.clear()
    await world.finishing.finish(JOB, "done")


async def test_a_failed_tidy_does_not_undo_or_hide_the_finish(world: World) -> None:
    world.tidy_fails = True
    assert "finished" in await world.finishing.finish(JOB, "done")
    assert await world.squads.finished() == {JOB}


async def test_the_last_member_finishing_deletes_the_squad(
    world: World, store: MessageStore
) -> None:
    await world.squads.remove("site", "b")
    await world.finishing.finish(JOB, "done")
    assert await world.squads.all() == []
    [report] = await store.unread_mail(LEAD)
    assert "the squad is deleted" in report.text


async def test_only_a_temporary_member_is_offered_the_tool(world: World) -> None:
    registry = ToolRegistry()
    register_finish_tool(registry, world.finishing)
    await world.squads.all()

    def scope(thread: str) -> OfferScope:
        offers = {FINISH: lambda: world.squads.temporary(thread)}
        return OfferScope(registry, offers)

    offered = {t: bool(scope(t).specs()) for t in (JOB, B, LEAD, "web:other")}
    assert offered == {JOB: True, B: False, LEAD: False, "web:other": False}
    call = ToolCall(id="1", name="finish", arguments={"result": "done"})
    refused = await scope(B).dispatch(call, ToolContext(B, "web"))
    assert refused == "error: tool 'finish' is not available here"


async def test_finish_is_refused_beside_other_calls(world: World) -> None:
    registry = ToolRegistry()
    register_finish_tool(registry, world.finishing)
    call = ToolCall(id="1", name="finish", arguments={"result": "done"})
    batch = {"role": "assistant", "tool_calls": [{"id": "1"}, {"id": "2"}]}
    token = CURRENT_TURN.set(Turn([batch], 0))
    try:
        reply = await registry.dispatch(call, ToolContext(JOB, "web"))
    finally:
        CURRENT_TURN.reset(token)
    assert "call finish alone" in reply
    assert JOB in await world.squads.grouped()


async def test_unread_mail_holds_the_finish(world: World) -> None:
    world.unread = True
    with pytest.raises(SquadError, match="unread messages"):
        await world.finishing.finish(JOB, "done")
    assert JOB in await world.squads.grouped() and world.tidied == []
    world.unread = False
    await world.finishing.finish(JOB, "done")


async def test_a_finish_that_changes_the_board_allows_a_new_stall_reminder(
    world: World, tasks: TaskBoard
) -> None:
    await tasks.create(LEAD, TaskChange(name="draft", assignees=(JOB,)))
    await tasks.create(LEAD, TaskChange(name="polish", assignees=(B,)))
    [site] = await world.squads.all()
    board = await world.squads.tasks(site)
    await tasks._store.save(site.id, [replace(t, reminded=True) for t in board], [])
    await world.finishing.finish(JOB, "sketch")
    assert [t.reminded for t in await world.squads.tasks(site)] == [False, False]


async def test_the_leader_is_woken_and_leftovers_end_before_the_worktree_sync(
    world: World, router: FakeRouter, monkeypatch: pytest.MonkeyPatch
) -> None:
    router.woken.clear()
    at_sync = []

    async def sync(keys: set[str]) -> None:
        at_sync.append((list(router.woken), list(world.tidied)))

    monkeypatch.setattr(world.squads._lock, "_on_change", sync)
    await world.finishing.finish(JOB, "done")
    assert at_sync == [([(JOB, [LEAD])], [JOB])]
