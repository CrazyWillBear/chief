"""Spend through the real daemon: which calls a squad is charged, and its limit.

Only the model and the device transports are faked, as in test_squad_daemon.
"""

import asyncio
from pathlib import Path
from typing import Any

from chief.boot.app import App
from chief.owner import primary_target
from chief.provider.base import Completion, ToolCall, Usage
from tests.fakes import FakeProvider, text_turn
from tests.peers.test_peers import called, owner, running
from tests.squads.test_squad_daemon import (
    LEADER,
    calls_with,
    from_chief,
    heard,
    leader_turns,
    on_web,
    squad_of_two,
    wakes_done,
)


def costed(cost: float, text: str = "", *calls: ToolCall) -> list[Any]:
    """One model call that costs ``cost`` dollars and answers with text or tools."""
    return [Completion(text=text, tool_calls=calls, usage=Usage(cost=cost))]


def read_file(call_id: str) -> ToolCall:
    """A harmless tool the gate pre-approves, so each call is a model step."""
    return ToolCall(id=call_id, name="read_file", arguments={"path": "README.md"})


async def alerts(app: App) -> list[str]:
    """What the owner was told that a squad reached its limit."""
    thread = primary_target(app.config)[1]
    messages = await app.store.load(thread)
    return [str(m["content"]) for m in messages if "reached its" in str(m["content"])]


async def test_a_members_turn_and_the_leaders_woken_turn_both_count(
    tmp_path: Path, sock_path: Path
) -> None:
    provider = FakeProvider([])
    provider.route(LEADER, [costed(0.10, "leader ok") for _ in range(3)])
    provider.route("WORK-A", [costed(0.25, "WORK-A done")])
    async with squad_of_two(tmp_path, sock_path, provider) as app:
        await app.dispatcher.handle(from_chief("web:a", "WORK-A"))
        assert await on_web(app, "/squad stop site") == (
            "squad site stopped; its members are held until /squad resume"
        )
        await heard(app, "web:lead", "was stopped")
        await wakes_done(app)
        assert await on_web(app, "/squad list") == (
            "squad site (stopped): led by lead; members: a; spent $0.35, no limit"
        )


async def test_reaching_the_limit_holds_the_squad_and_alerts_the_owner_once(
    tmp_path: Path, sock_path: Path
) -> None:
    provider = FakeProvider([])
    provider.route(LEADER, leader_turns())
    provider.route(
        "WORK-A",
        [
            costed(0.6, "", read_file("r1")),
            costed(0.6, "", read_file("r2")),
            text_turn("never reached"),
        ],
    )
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
    provider.route(
        "WORK-A",
        [
            costed(0.6, "", read_file("r1")),
            costed(0.6, "", read_file("r2")),
            text_turn("never reached"),
        ],
    )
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
    provider.route(
        "WORK-A",
        [
            costed(0.6, "", read_file("r1")),
            costed(0.6, "", read_file("r2")),
            text_turn("never reached"),
        ],
    )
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
    provider.route(
        "WORK-A",
        [
            costed(0.6, "", read_file("r1")),
            costed(0.6, "", read_file("r2")),
            text_turn("never reached"),
        ],
    )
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
