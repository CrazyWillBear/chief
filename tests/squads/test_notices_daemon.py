"""Stop notices to a squad's leader, through the real daemon (#439).

A leader's message drives a member's real turn, and the turn's end sends the
leader one notice from code. Only the model is faked: FakeProvider picks each
call's script by what its transcript holds, so a route's marker must be unique
to the thread it is for.
"""

import asyncio
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import select

from chief.adapters.base import SYSTEM, Message
from chief.boot.app import App
from chief.peers.envelope import PeerMessage
from chief.persistence.models import PeerMessageRow
from chief.provider.base import ProviderError
from tests.boot.test_app import DAILY_CHECKIN
from tests.fakes import FakeProvider, text_turn, tool_turn
from tests.peers.test_peers import Ticks, called, killed, mail_in, rebooted
from tests.squads.test_held_calls import ASKED, escalate, tripping
from tests.squads.test_squad_cards import press, wake, web_squad
from tests.squads.test_squad_daemon import on_web, settled
from tests.subagents.test_subagents_async import AGENT_MD, SPAWN_PASSES, SUB_PROMPT

LEAD = "web:lead"
MEMBER = "web:a"
GO = "LEAD-GO"
APPROVED = ("send_msg", "spawn_agent")


def lead_says(text: str) -> Message:
    """A turn the leader's own thread starts: a monitor or schedule wake."""
    return Message("web", SYSTEM, LEAD, text)


def leader_task() -> list[Any]:
    """The leader's turn on GO: one task to the member, then a reply."""
    return [tool_turn("send_msg", {"to": MEMBER, "text": "task"}), text_turn("sent")]


async def notices(app: App, leader: str = LEAD) -> list[str]:
    """The stop notices sent to the leader, read or not, oldest first."""
    async with app.store._factory() as db:
        rows = await db.scalars(
            select(PeerMessageRow)
            .where(PeerMessageRow.recipient == leader)
            .order_by(PeerMessageRow.created_at)
        )
        return [
            row.text
            for row in rows
            if "from chief]" in row.text and row.sender != "chief"
        ]


async def test_one_leader_message_and_one_member_turn_send_one_notice(
    tmp_path: Path, sock_path: Path
) -> None:
    provider = FakeProvider([])
    provider.route("from chief]", [text_turn("ok"), text_turn("ok")])
    provider.route(
        "from session web:lead, which speaks for the owner]",
        [text_turn("x" * 3000), text_turn("y")],
    )
    provider.route(GO, leader_task())
    async with web_squad(tmp_path, sock_path, provider, gate_approved=APPROVED) as (
        app,
        _client,
    ):
        ticks = Ticks(app)
        await app.dispatcher.handle(lead_says(GO))
        await ticks.wait(MEMBER)

        [notice] = await notices(app)
        assert "Member web:a stopped: finished." in notice
        assert "x" * 2000 + "…" in notice and "x" * 2001 not in notice
        await ticks.wait(LEAD, 2)  # the leader's turn on GO, then on the notice
        [read] = await mail_in(app, LEAD)
        assert "stopped: finished." in read["content"]

        await wake(app)
        await ticks.wait(MEMBER, 2)
        assert await notices(app) == [notice]


async def test_a_member_that_messaged_the_leader_in_its_turn_gets_no_notice(
    tmp_path: Path, sock_path: Path
) -> None:
    provider = FakeProvider([])
    provider.route("from chief]", [text_turn("ok")])
    provider.route("from session web:a]", [text_turn("heard"), text_turn("heard")])
    provider.route(
        "from session web:lead, which speaks for the owner]",
        [tool_turn("send_msg", {"to": LEAD, "text": "done"}), text_turn("told")],
    )
    provider.route(GO, leader_task())
    async with web_squad(tmp_path, sock_path, provider, gate_approved=APPROVED) as (
        app,
        _client,
    ):
        ticks = Ticks(app)
        await app.dispatcher.handle(lead_says(GO))
        await ticks.wait(MEMBER)
        assert await notices(app) == []

        async with asyncio.timeout(5):
            while not await mail_in(app, LEAD):
                await asyncio.sleep(0.02)
        assert "done" in (await mail_in(app, LEAD))[0]["content"]
        assert await notices(app) == []


async def test_a_turn_started_by_another_member_or_a_wake_gets_no_notice(
    tmp_path: Path, sock_path: Path
) -> None:
    provider = FakeProvider([])
    provider.route("from chief]", [text_turn("ok")])
    provider.route(
        "B-GO", [tool_turn("send_msg", {"to": MEMBER, "text": "hi"}), text_turn("sent")]
    )
    provider.route(
        "from session web:lead, which speaks for the owner]",
        [text_turn("first"), text_turn("from b"), text_turn("from wake")],
    )
    provider.route(GO, leader_task())
    async with web_squad(
        tmp_path, sock_path, provider, "b", gate_approved=APPROVED
    ) as (app, _client):
        ticks = Ticks(app)
        await app.dispatcher.handle(lead_says(GO))
        await ticks.wait(MEMBER)
        [first] = await notices(app)

        await app.dispatcher.handle(Message("web", SYSTEM, "web:b", "B-GO"))
        await ticks.wait(MEMBER, 2)
        await wake(app)
        await ticks.wait(MEMBER, 3)
        assert await notices(app) == [first]


async def test_a_member_stopped_on_a_card_is_reported_again_once_it_finishes(
    tmp_path: Path, sock_path: Path
) -> None:
    provider = FakeProvider([])
    provider.route("from chief]", [text_turn("ok")] * 3)
    provider.route(
        "from session web:lead, which speaks for the owner]",
        [
            tool_turn("schedule", DAILY_CHECKIN),
            text_turn("asked"),
            text_turn("still waiting"),
            text_turn("finished"),
        ],
    )
    provider.route(GO, leader_task())
    async with web_squad(tmp_path, sock_path, provider, gate_approved=APPROVED) as (
        app,
        client,
    ):
        ticks = Ticks(app)
        await app.dispatcher.handle(lead_says(GO))
        await ticks.wait(MEMBER)
        [waiting] = await notices(app)
        assert "stopped: waiting for approval #1." in waiting

        await wake(app)
        await ticks.wait(MEMBER, 2)
        assert await notices(app) == [waiting]

        assert await press(client) == 200
        await ticks.wait(MEMBER, 3)
        [_, finished] = await notices(app)
        assert "stopped: finished." in finished


async def test_a_card_answered_while_the_turn_runs_gives_one_notice_after_it(
    tmp_path: Path, sock_path: Path
) -> None:
    hold = asyncio.Event()
    provider = FakeProvider([])
    provider.route("from chief]", [text_turn("ok")] * 2)
    provider.route(
        "waiting for owner approval (#1)",
        [text_turn("asked"), text_turn("member read it")],
        hold=hold,
    )
    provider.route(
        "from session web:lead, which speaks for the owner]",
        [tool_turn("schedule", DAILY_CHECKIN)],
    )
    provider.route(GO, leader_task())
    async with web_squad(tmp_path, sock_path, provider, gate_approved=APPROVED) as (
        app,
        client,
    ):
        ticks = Ticks(app)
        await app.dispatcher.handle(lead_says(GO))
        await called(provider, "waiting for owner approval (#1)")
        assert await press(client) == 200
        session = app.dispatcher._manager.peek(MEMBER)
        assert session is not None
        async with asyncio.timeout(5):
            while not session._outcomes:
                await asyncio.sleep(0.01)
        hold.set()

        await ticks.wait(MEMBER, 2)
        [only] = await notices(app)
        assert "stopped: finished." in only
        # Its text is the outcome turn's, not the paused turn's "asked".
        assert "member read it" in only and "asked" not in only


async def test_a_member_whose_turn_errors_says_so(
    tmp_path: Path, sock_path: Path
) -> None:
    provider = FakeProvider([])
    provider.route("from chief]", [text_turn("ok")])
    provider.route(
        "from session web:lead, which speaks for the owner]", [ProviderError("boom")]
    )
    provider.route(GO, leader_task())
    async with web_squad(tmp_path, sock_path, provider, gate_approved=APPROVED) as (
        app,
        _client,
    ):
        ticks = Ticks(app)
        await app.dispatcher.handle(lead_says(GO))
        await ticks.wait(MEMBER)
        [notice] = await notices(app)
        assert "Member web:a stopped: error." in notice
        assert "error: boom" in notice


async def test_a_member_with_subagents_still_running_reports_again_when_done(
    tmp_path: Path, sock_path: Path
) -> None:
    (tmp_path / "agents").mkdir()
    (tmp_path / "agents" / "researcher.md").write_text(AGENT_MD)
    hold = asyncio.Event()
    provider = FakeProvider([])
    provider.route(SUB_PROMPT, [text_turn("sub findings")], hold=hold)
    provider.route("from chief]", [text_turn("ok")] * 2)
    provider.route(
        "from session web:lead, which speaks for the owner]",
        [
            tool_turn("spawn_agent", {"name": "researcher", "task": "dig"}),
            text_turn("spawned"),
            text_turn("member finished"),
        ],
    )
    provider.route(GO, leader_task())
    async with web_squad(
        tmp_path,
        sock_path,
        provider,
        agents_dir=tmp_path / "agents",
        gate_approved=APPROVED,
        **SPAWN_PASSES,
    ) as (app, _client):
        ticks = Ticks(app)
        await app.dispatcher.handle(lead_says(GO))
        await ticks.wait(MEMBER)
        [paused] = await notices(app)
        assert "stopped: subagents still running." in paused

        hold.set()
        async with asyncio.timeout(5):
            while len(await notices(app)) < 2:
                await asyncio.sleep(0.02)
        finished = (await notices(app))[1]
        assert "stopped: finished." in finished and "member finished" in finished


async def test_a_member_that_stops_while_a_result_is_saved_still_reports_its_final_text(
    tmp_path: Path, sock_path: Path
) -> None:
    (tmp_path / "agents").mkdir()
    (tmp_path / "agents" / "researcher.md").write_text(AGENT_MD)
    hold = asyncio.Event()
    spawned = "its result will arrive as a message"
    provider = FakeProvider([])
    provider.route(SUB_PROMPT, [text_turn("sub findings")])
    provider.route("from chief]", [text_turn("ok")] * 2)
    provider.route(
        spawned, [text_turn("spawned"), text_turn("member finished")], hold=hold
    )
    provider.route(
        "from session web:lead, which speaks for the owner]",
        [tool_turn("spawn_agent", {"name": "researcher", "task": "dig"})],
    )
    provider.route(GO, leader_task())
    async with web_squad(
        tmp_path,
        sock_path,
        provider,
        agents_dir=tmp_path / "agents",
        gate_approved=APPROVED,
        **SPAWN_PASSES,
    ) as (app, _client):
        assert app.peers is not None
        real_deliver = app.peers.pool._deliver
        saving, release = asyncio.Event(), asyncio.Event()

        async def held(message: PeerMessage, channel: str, rendered: str) -> None:
            saving.set()
            await release.wait()
            await real_deliver(message, channel, rendered)

        app.peers.pool._deliver = held
        ticks = Ticks(app)
        await app.dispatcher.handle(lead_says(GO))
        await called(provider, spawned)
        await asyncio.wait_for(saving.wait(), timeout=5)
        hold.set()
        await ticks.wait(MEMBER)
        [paused] = await notices(app)
        assert "stopped: subagents still running." in paused

        release.set()
        await ticks.wait(MEMBER, 2)
        [_, finished] = await notices(app)
        assert "stopped: finished." in finished and "member finished" in finished


async def test_a_notice_saved_before_a_death_is_read_once_after_it(
    tmp_path: Path, sock_path: Path
) -> None:
    member_hold = asyncio.Event()
    busy_hold = asyncio.Event()
    provider = FakeProvider([])
    provider.route("from chief]", [text_turn("ok")])
    provider.route("LEAD-BUSY", [text_turn("busy")], hold=busy_hold)
    provider.route(GO, leader_task())
    provider.route(
        "from session web:lead, which speaks for the owner]",
        [text_turn("member done")],
        hold=member_hold,
    )
    async with web_squad(tmp_path, sock_path, provider, gate_approved=APPROVED) as (
        app,
        _client,
    ):
        ticks = Ticks(app)
        await app.dispatcher.handle(lead_says(GO))
        busy = asyncio.create_task(app.dispatcher.handle(lead_says("LEAD-BUSY")))
        await called(provider, "LEAD-BUSY")
        member_hold.set()
        await ticks.wait(MEMBER)
        left = killed(tmp_path, "left")
        busy.cancel()

    second = FakeProvider([])
    second.route("from chief]", [text_turn("ok")])
    second.route("LEAD-BUSY", [text_turn("resumed")])
    async with rebooted(left, sock_path, second) as app:
        read = [m for m in await mail_in(app, LEAD) if "from chief]" in m["content"]]
        assert len(read) == 1
        assert len(await notices(app)) == 1
        assert await app.store.unread_mail(LEAD) == []


async def test_a_leaders_post_that_woke_the_member_owes_it_a_notice(
    tmp_path: Path, sock_path: Path
) -> None:
    provider = FakeProvider([])
    provider.route("from chief]", [text_turn("ok")])
    provider.route("New, from lead,", [text_turn("done")])
    provider.route(
        GO, [tool_turn("group_chat", {"text": "@a task"}), text_turn("posted")]
    )
    async with web_squad(tmp_path, sock_path, provider, gate_approved=APPROVED) as (
        app,
        _client,
    ):
        ticks = Ticks(app)
        await app.dispatcher.handle(lead_says(GO))
        await ticks.wait(MEMBER)

        [notice] = await notices(app)
        assert "Member web:a stopped: finished." in notice


@pytest.mark.parametrize(("post", "owed"), [("@lead done", 0), ("done", 1)])
async def test_a_member_post_counts_as_heard_only_if_it_woke_the_leader(
    tmp_path: Path, sock_path: Path, post: str, owed: int
) -> None:
    provider = FakeProvider([])
    provider.route("from chief]", [text_turn("ok")])
    provider.route(
        "New, from a,",
        [text_turn("seen"), text_turn("seen")],
    )
    provider.route(
        "from session web:lead, which speaks for the owner]",
        [tool_turn("group_chat", {"text": post}), text_turn("posted")],
    )
    provider.route(GO, leader_task())
    async with web_squad(tmp_path, sock_path, provider, gate_approved=APPROVED) as (
        app,
        _client,
    ):
        ticks = Ticks(app)
        await app.dispatcher.handle(lead_says(GO))
        await ticks.wait(MEMBER)
        await ticks.wait(LEAD, 2)  # the leader's turn on GO, then on the post or notice

        assert len(await notices(app)) == owed


async def test_a_leaders_post_that_did_not_wake_the_member_owes_it_nothing(
    tmp_path: Path, sock_path: Path
) -> None:
    provider = FakeProvider([])
    provider.route("from chief]", [text_turn("ok")])
    provider.route("MEMBER-GO", [text_turn("read")])
    provider.route(GO, [tool_turn("group_chat", {"text": "fyi"}), text_turn("posted")])
    async with web_squad(tmp_path, sock_path, provider, gate_approved=APPROVED) as (
        app,
        _client,
    ):
        ticks = Ticks(app)
        await app.dispatcher.handle(lead_says(GO))
        await ticks.wait(LEAD)
        await wake(app)
        await ticks.wait(MEMBER)

        assert "fyi" in (await mail_in(app, MEMBER))[0]["content"]
        assert await notices(app) == []


async def test_a_stopped_member_with_a_held_call_says_it_is_held(
    tmp_path: Path, sock_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with tripping(
        tmp_path, sock_path, monkeypatch, [text_turn("noted") for _ in range(8)]
    ) as box:
        await box.lead_says()

        [notice] = await notices(box.app)
        assert "Member web:a stopped: held call #1." in notice


async def test_a_held_call_escalated_before_its_turn_stops_reads_as_waiting(
    tmp_path: Path, sock_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    release = asyncio.Event()
    async with tripping(
        tmp_path, sock_path, monkeypatch, [text_turn("noted") for _ in range(8)]
    ) as box:
        box.provider.route("held (#1)", [text_turn("carrying on")], hold=release)
        turn = asyncio.create_task(box.lead_says())
        await called(box.provider, "held (#1)")
        await escalate(box.app, LEAD, **ASKED)
        release.set()
        await turn

        [notice] = await notices(box.app)
        assert "Member web:a stopped: waiting for approval #1." in notice


async def test_a_board_post_that_does_not_wake_the_member_does_not_hold_back_its_notice(
    tmp_path: Path, sock_path: Path
) -> None:
    release = asyncio.Event()
    provider = FakeProvider([])
    provider.route("from chief]", [text_turn("ok")])
    provider.route(
        "from session web:lead, which speaks for the owner]",
        [text_turn("done")],
        hold=release,
    )
    provider.route(
        "LEAD-FYI", [tool_turn("group_chat", {"text": "fyi"}), text_turn("posted")]
    )
    provider.route(GO, leader_task())
    async with web_squad(tmp_path, sock_path, provider, gate_approved=APPROVED) as (
        app,
        _client,
    ):
        ticks = Ticks(app)
        await app.dispatcher.handle(lead_says(GO))
        await called(
            provider, "from session web:lead, which speaks for the owner]"
        )  # the member is mid-turn
        await app.dispatcher.handle(lead_says("LEAD-FYI"))
        assert "fyi" in str(provider.calls)  # the post is stored, mid-turn
        release.set()
        await ticks.wait(MEMBER)

        [notice] = await notices(app)
        assert "Member web:a stopped: finished." in notice


async def test_a_squad_stop_sends_no_notice_and_the_resume_sends_one(
    tmp_path: Path, sock_path: Path
) -> None:
    hold = asyncio.Event()
    provider = FakeProvider([])
    provider.route("from chief]", [text_turn("ok")] * 3)
    provider.route(
        "from session web:lead, which speaks for the owner]",
        [tool_turn("read_file", {"path": "README.md"}), text_turn("done")],
        hold=hold,
    )
    provider.route(GO, leader_task())
    async with web_squad(tmp_path, sock_path, provider, gate_approved=APPROVED) as (
        app,
        _client,
    ):
        ticks = Ticks(app)
        await app.dispatcher.handle(lead_says(GO))
        await called(
            provider, "from session web:lead, which speaks for the owner]"
        )  # the member is mid-turn
        await on_web(app, "/squad stop site")
        hold.set()
        await ticks.wait(MEMBER)
        assert await notices(app) == []

        await on_web(app, "/squad resume site")
        await settled(app, MEMBER, "done")
        await ticks.wait(MEMBER, 2)
        [notice] = await notices(app)
        assert "Member web:a stopped: finished." in notice
