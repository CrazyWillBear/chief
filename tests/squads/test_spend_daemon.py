"""Spend through the real daemon: which calls a squad is charged, and its limit.

Only the model and the device transports are faked, as in test_squad_daemon.
"""

import asyncio
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import select

from chief.boot.app import App
from chief.owner import primary_target
from chief.persistence.models import SpendRow
from chief.provider.base import Completion, ToolCall, Usage
from tests.fakes import FakeProvider, text_turn, tool_turn
from tests.peers.test_peers import Ticks, called, owner, running
from tests.squads.test_held_calls import tripping
from tests.squads.test_notices_daemon import notices
from tests.squads.test_squad_daemon import (
    LEADER,
    calls_with,
    from_chief,
    heard,
    leader_turns,
    on_web,
    squad_of_two,
    state,
    wakes_done,
)
from tests.squads.test_squad_tool import answer, next_card, open_cards, results, turn
from tests.squads.test_temporary_daemon import add_job, finish, provider_for
from tests.subagents.test_subagents_async import AGENT_MD, SPAWN_PASSES, SUB_PROMPT

REMOVE_B = {"action": "remove", "name": "site", "session": "b"}


def costed(cost: float, text: str = "", *calls: ToolCall) -> list[Any]:
    """One model call that costs ``cost`` dollars and answers with text or tools."""
    return [Completion(text=text, tool_calls=calls, usage=Usage(cost=cost))]


def read_file(call_id: str) -> ToolCall:
    """A harmless tool the gate pre-approves, so each call is a model step."""
    return ToolCall(id=call_id, name="read_file", arguments={"path": "README.md"})


def route_crossing(provider: FakeProvider) -> None:
    """Script WORK-A to cross a $1 limit on its second call; no third is due."""
    provider.route(
        "WORK-A",
        [
            costed(0.6, "", read_file("r1")),
            costed(0.6, "", read_file("r2")),
            text_turn("never reached"),
        ],
    )


async def alerts(app: App) -> list[str]:
    """What the owner was told that a squad reached its limit."""
    thread = primary_target(app.config)[1]
    messages = await app.store.load(thread)
    return [str(m["content"]) for m in messages if "reached its" in str(m["content"])]


async def test_member_subagent_and_woken_leader_calls_count_but_owner_chat_does_not(
    tmp_path: Path, sock_path: Path
) -> None:
    provider = FakeProvider([])
    provider.route(
        LEADER,
        [costed(5.00, "talked"), *[costed(0.10, "leader ok") for _ in range(3)]],
    )
    provider.route(SUB_PROMPT, [costed(1.00, "found it")])
    provider.route(
        "SPAWN-WORK",
        [
            costed(
                0.25,
                "",
                ToolCall(
                    id="s1",
                    name="spawn_agent",
                    arguments={
                        "name": "researcher",
                        "task": "dig into it",
                        "wait": True,
                    },
                ),
            ),
            costed(0.25, "done"),
        ],
    )
    agents = tmp_path / "agents"
    agents.mkdir()
    (agents / "researcher.md").write_text(AGENT_MD)
    async with squad_of_two(
        tmp_path, sock_path, provider, agents_dir=agents, **SPAWN_PASSES
    ) as app:
        await app.dispatcher.handle(owner("web", "web:lead", "LEAD-TALK"))
        await app.dispatcher.handle(from_chief("web:a", "SPAWN-WORK"))
        assert await on_web(app, "/squad stop site") == (
            "squad site stopped; its members are held until /squad resume"
        )
        await heard(app, "web:lead", "was stopped")
        await wakes_done(app)
        assert await on_web(app, "/squad list") == (
            "squad site (stopped): led by lead; members: a; spent $1.60, no limit"
        )


async def test_reaching_the_limit_holds_the_squad_and_alerts_the_owner_once(
    tmp_path: Path, sock_path: Path
) -> None:
    provider = FakeProvider([])
    provider.route(LEADER, leader_turns())
    route_crossing(provider)
    async with squad_of_two(tmp_path, sock_path, provider) as app:
        assert (
            await on_web(app, "/squad limit site 1") == "squad site limit set to $1.00"
        )
        await app.dispatcher.handle(from_chief("web:a", "WORK-A"))
        await heard(app, "web:lead", "was stopped")
        await wakes_done(app)

        assert len(calls_with(provider, "WORK-A")) == 2
        assert "site (stopped)" in await on_web(app, "/squad list")
        assert len(await alerts(app)) == 1


async def test_a_web_main_leader_is_held_without_deadlock_and_alerted_once(
    tmp_path: Path, sock_path: Path
) -> None:
    provider = FakeProvider([])
    provider.route(LEADER, leader_turns())
    route_crossing(provider)
    async with running(tmp_path, sock_path, provider) as (app, _, _web):
        await app.store.ensure_session("web:a", "web")
        await on_web(app, "/squad new site", thread="web:main")
        await on_web(app, "/squad add site a", thread="web:main")
        await on_web(app, "/squad limit site 1", thread="web:main")

        async with asyncio.timeout(5):
            await app.dispatcher.handle(from_chief("web:a", "WORK-A"))
        await heard(app, "web:main", "was stopped")
        await wakes_done(app)

        assert len(calls_with(provider, "WORK-A")) == 2
        assert len(await alerts(app)) == 1


async def test_a_member_crossing_the_limit_does_not_wait_on_a_leader_mid_turn(
    tmp_path: Path, sock_path: Path
) -> None:
    hold_leader = asyncio.Event()
    provider = FakeProvider([])
    provider.route(LEADER, leader_turns(), hold=hold_leader)
    route_crossing(provider)
    async with squad_of_two(tmp_path, sock_path, provider) as app:
        assert (
            await on_web(app, "/squad limit site 1") == "squad site limit set to $1.00"
        )
        lead = asyncio.create_task(
            app.dispatcher.handle(owner("web", "web:lead", "LEAD-TALK"))
        )
        await called(provider, LEADER)

        async with asyncio.timeout(5):
            await app.dispatcher.handle(from_chief("web:a", "WORK-A"))
        hold_leader.set()
        await lead
        await heard(app, "web:lead", "was stopped")
        await wakes_done(app)

        assert len(calls_with(provider, "WORK-A")) == 2
        assert len(await alerts(app)) == 1


async def test_the_owner_is_alerted_live_when_the_primary_thread_cannot_record_it(
    tmp_path: Path, sock_path: Path
) -> None:
    provider = FakeProvider([])
    provider.route(LEADER, leader_turns())
    route_crossing(provider)
    async with running(tmp_path, sock_path, provider) as (app, device, web):
        for thread in ("web:lead", "web:a"):
            await app.store.ensure_session(thread, "web")
        await on_web(app, "/squad new site")
        await on_web(app, "/squad add site a")
        await on_web(app, "/squad limit site 1")
        channel, primary = primary_target(app.config)
        # Opening the session first keeps boot's repair from answering the call.
        await app.dispatcher._manager.get_or_create(primary, channel)
        call = {
            "id": "c1",
            "type": "function",
            "function": {"name": "x", "arguments": "{}"},
        }
        await app.store.append(
            primary, [{"role": "assistant", "content": "", "tool_calls": [call]}]
        )

        await app.dispatcher.handle(from_chief("web:a", "WORK-A"))
        await heard(app, "web:lead", "was stopped")
        await wakes_done(app)

        adapter = {"imessage": device, "web": web}[channel]
        assert len([t for _, t in adapter.sent if "reached its" in t]) == 1


@pytest.mark.parametrize(
    ("verdict", "members", "outcome"),
    [
        ("no", ["web:a", "web:b"], "not removed"),
        ("yes", ["web:a"], "removed b from squad site"),
    ],
)
async def test_removing_a_member_of_a_squad_at_its_limit_asks_the_owner_first(
    tmp_path: Path, sock_path: Path, verdict: str, members: list[str], outcome: str
) -> None:
    provider = FakeProvider([])
    provider.route("REMOVE-GO", [tool_turn("squad", REMOVE_B), text_turn("done")])
    provider.route(LEADER, leader_turns())
    provider.route("WORK-A", [costed(1.0, "WORK-A done")])
    async with squad_of_two(tmp_path, sock_path, provider) as app:
        await app.store.ensure_session("web:b", "web")
        await on_web(app, "/squad add site b")
        assert (
            await on_web(app, "/squad limit site 1") == "squad site limit set to $1.00"
        )
        await app.dispatcher.handle(from_chief("web:a", "WORK-A"))
        await heard(app, "web:lead", "was stopped")
        await wakes_done(app)

        pending = turn(app, "web:lead", "REMOVE-GO")
        card = await next_card(app, "web:lead")
        answer(app, "web:lead", f"{verdict} {card}")
        await pending

        assert await state(app) == {"site": ("web:lead", members)}
        assert any(outcome in r for r in await results(app, "web:lead"))


async def test_removing_a_member_under_the_limit_asks_nothing(
    tmp_path: Path, sock_path: Path
) -> None:
    provider = FakeProvider([])
    provider.route("REMOVE-GO", [tool_turn("squad", REMOVE_B), text_turn("done")])
    provider.route(LEADER, leader_turns())
    async with squad_of_two(tmp_path, sock_path, provider) as app:
        await app.store.ensure_session("web:b", "web")
        await on_web(app, "/squad add site b")
        await on_web(app, "/squad limit site 1")

        await app.dispatcher.handle(owner("web", "web:lead", "REMOVE-GO"))

        assert open_cards(app, "web:lead") == []
        assert await state(app) == {"site": ("web:lead", ["web:a"])}


async def charges(app: App, thread: str) -> list[tuple[float, bool]]:
    """What each call of a thread's cost, and whether a squad was charged it."""
    async with app.store._factory() as db:
        rows = await db.scalars(
            select(SpendRow)
            .where(SpendRow.thread_key == thread, SpendRow.cost > 0)
            .order_by(SpendRow.id)
        )
        return [(row.cost, row.squad is not None) for row in rows]


async def test_a_leader_woken_by_the_stop_notice_of_a_held_call_is_charged(
    tmp_path: Path, sock_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    release = asyncio.Event()
    # The leader's turns: on the held call, then on the member's stop notice.
    leader = [costed(0.25, "noted"), costed(0.5, "seen"), text_turn("ok")]
    async with tripping(tmp_path, sock_path, monkeypatch, leader) as box:
        box.provider.route("held (#1)", [text_turn("carrying on")], hold=release)
        ticks = Ticks(box.app)  # lead_says is reading box.ticks
        box.app.dispatcher.hold(["web:a"])  # so no mail lands in the leader's chat
        asked = asyncio.create_task(box.lead_says())
        await ticks.wait("web:lead")
        box.app.dispatcher.release("web:a")
        await ticks.wait("web:lead", 2)  # the held call
        release.set()
        await asked
        await ticks.wait("web:lead", 3)

        [notice] = await notices(box.app)
        assert "stopped: held call #1." in notice
        assert await charges(box.app, "web:lead") == [(0.25, True), (0.5, True)]


@pytest.mark.parametrize("last", [False, True])
async def test_a_leader_woken_by_a_finished_member_is_charged_while_its_squad_stands(
    tmp_path: Path, sock_path: Path, last: bool
) -> None:
    lead = [add_job(), text_turn("made it"), costed(0.5, "read it")]
    provider = provider_for(lead=lead, job=[finish()])
    # With the squad gone, the leader's prompt no longer calls it one.
    provider.route("42 files", [costed(0.5, "read it")])
    async with squad_of_two(tmp_path, sock_path, provider) as app:
        app.dispatcher.hold(["web:job"])
        await app.dispatcher.handle(from_chief("web:lead", "go"))
        if last:
            await on_web(app, "/squad remove site a")
        app.dispatcher.release("web:job")
        await heard(app, "web:lead", "42 files")
        await wakes_done(app)

        assert ("site" in await state(app)) is not last
        assert await charges(app, "web:lead") == [(0.5, not last)]
