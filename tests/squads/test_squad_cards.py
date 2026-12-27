"""A member's approval cards, answered in its leader's thread, in the real daemon.

Only the model, Messages.app and the subagent's file are stand-ins: the gate,
the broker, the web routes, the iMessage poll and the database are real.
"""

import asyncio
import json
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import httpx
import pytest

from chief.adapters.base import SYSTEM, Message
from chief.approvals import Card
from chief.boot.app import App
from tests.adapters.test_imessage import OWNER
from tests.boot.test_app import (
    DAILY_CHECKIN,
    boot,
    carding_config,
    shutdown,
    web_cockpit,
)
from tests.boot.test_imessage_approvals_boot import (
    ONCE_TAPBACK,
    fake_messages,
    until,
)
from tests.fakes import FakeProvider, text_turn, tool_turn
from tests.peers.test_peers import Ticks, mail_in
from tests.squads.test_squad_daemon import on_web
from tests.subagents.test_subagents_async import AGENT_MD, SUB_PROMPT

TAG = "member a: approve tool call schedule("


def carding() -> FakeProvider:
    """web:a makes a call that cards, then reads its outcome."""
    provider = FakeProvider([])
    provider.route(
        "MEMBER-GO",
        [
            tool_turn("schedule", DAILY_CHECKIN),
            text_turn("asked"),
            *[text_turn("member read it") for _ in range(3)],
        ],
    )
    return provider


async def wake(app: App, text: str = "MEMBER-GO") -> None:
    # A monitor or schedule: the owner does not type to a member.
    await app.dispatcher.handle(Message("web", SYSTEM, "web:a", text))


async def member_wakes(app: App) -> None:
    ticks = Ticks(app)
    await wake(app)
    await ticks.wait("web:a")


async def results(app: App, thread: str) -> list[str]:
    """The outcomes stored in a thread by approval_result."""
    transcript = await app.store.load(thread)
    ids = {
        call["id"]
        for m in transcript
        for call in m.get("tool_calls") or ()
        if call["function"]["name"] == "approval_result"
    }
    return [str(m["content"]) for m in transcript if m.get("tool_call_id") in ids]


async def form(app: App, leader: str = "lead", *members: str) -> None:
    for thread in ("web:lead", "web:a", "web:b"):
        await app.store.ensure_session(thread, "web")
    await on_web(app, f"/squad new site --leader {leader}", "web:main")
    for member in members or ("a",):
        assert "joined" in await on_web(app, f"/squad add site {member}", "web:main")


def cards(app: App) -> list[Card]:
    broker = app.dispatcher._approvals
    assert broker is not None
    return broker.open_cards()


@asynccontextmanager
async def web_squad(
    tmp_path: Path, sock_path: Path, provider: FakeProvider, *members: str, **conf: Any
) -> AsyncIterator[tuple[App, httpx.AsyncClient]]:
    """web:lead leads web:a, and any others named."""
    async with web_cockpit(tmp_path, sock_path, provider, **conf) as (app, client, _):
        await form(app, "lead", "a", *members)
        yield app, client


async def replayed(app: App, client: httpx.AsyncClient, thread: str) -> list[Any]:
    """The cards a page opened on ``thread`` now is sent."""
    before = len(app.hub._watchers)

    async def end_stream() -> None:
        while len(app.hub._watchers) == before:
            await asyncio.sleep(0)
        app.hub.close()

    ending = asyncio.create_task(end_stream())
    body = (await client.get("/events", params={"thread": thread})).text
    await ending
    frames = [json.loads(line[6:]) for line in body.splitlines() if line]
    return [frame for frame in frames if frame["type"] == "approval"]


async def press(client: httpx.AsyncClient, answer: str = "yes") -> int:
    body = {"id": 1, "answer": answer}
    return (await client.post("/approve", json=body)).status_code


async def test_a_web_leader_sees_the_card_and_its_button_runs_the_members_call(
    tmp_path: Path, sock_path: Path
) -> None:
    async with web_squad(tmp_path, sock_path, carding()) as (app, client):
        lead = app.hub.listen("web:lead")
        await member_wakes(app)

        [card] = [f for f in _drain(lead) if f["type"] == "approval"]
        assert card["thread"] == "web:lead"
        assert card["question"].startswith(TAG)
        assert card["title"] == "Member a: Allow “schedule”?"
        assert dict(card["args"]) == DAILY_CHECKIN
        app.hub.drop(lead)
        # As the stream sends it: JSON, where the argument pairs are lists.
        assert await replayed(app, client, "web:lead") == [json.loads(json.dumps(card))]
        assert await replayed(app, client, "web:a") == []
        listed = await on_web(app, "/approvals", "web:main")
        assert "#1 web:a (answer in web:lead) · " in listed

        ticks = Ticks(app)
        assert await press(client) == 200
        await ticks.wait("web:a")
        [schedule] = await app.cron_service.list_enabled()
        assert schedule.spec == DAILY_CHECKIN["spec"]
        [outcome] = await results(app, "web:a")
        assert "approved #1:" in outcome
        assert await app.store.load("web:lead") == []


@pytest.mark.parametrize("how", ["tapback", "number"])
async def test_an_imessage_leader_answers_a_members_card(
    tmp_path: Path, sock_path: Path, monkeypatch: pytest.MonkeyPatch, how: str
) -> None:
    store, sent = fake_messages(tmp_path, monkeypatch)
    config = carding_config(
        tmp_path,
        sock_path,
        imessage_enabled=True,
        imessage_owner_handles=(OWNER,),
        imessage_db_path=store.path,
        imessage_poll_seconds=0.05,
        imessage_mode="dedicated",
    )
    app, streams = await boot(config, carding())
    try:
        await form(app, OWNER)
        mark = len(sent)
        await member_wakes(app)
        [card] = sent[mark:]
        assert card.startswith(TAG)

        ticks = Ticks(app)
        if how == "tapback":
            store.add_message(
                OWNER,
                "Liked a message",
                tapback=ONCE_TAPBACK,
                target=f"p:0/SENT{len(sent)}",
                chat=OWNER,
            )
        else:
            store.add_message(OWNER, "yes 1", chat=OWNER)
        await ticks.wait("web:a")
        assert len(await app.cron_service.list_enabled()) == 1
        [outcome] = await results(app, "web:a")
        assert "approved #1:" in outcome
        assert await app.store.load(OWNER) == []
        assert sent[mark:] == [card]
    finally:
        await shutdown(app, streams)


async def test_a_members_subagent_cards_the_leader_in_the_members_name(
    tmp_path: Path, sock_path: Path
) -> None:
    agents = tmp_path / "agents"
    agents.mkdir()
    (agents / "researcher.md").write_text(AGENT_MD)
    notes = tmp_path / "notes.txt"
    notes.write_text("the notes")
    provider = FakeProvider([])
    provider.route(
        SUB_PROMPT,
        [tool_turn("read_file", {"path": str(notes)}), text_turn("sub done")],
    )
    provider.route(
        "MEMBER-GO",
        [
            tool_turn("spawn_agent", {"name": "researcher", "task": "dig"}),
            *(text_turn(f"turn {n}") for n in range(3)),
        ],
    )
    async with web_squad(
        tmp_path,
        sock_path,
        provider,
        agents_dir=agents,
        gate_approved=("spawn_agent",),
        gate_always_ask=("read_file",),
        typesafe_screen_tools=("shell",),
    ) as (app, client):
        await wake(app)
        await until(lambda: bool(cards(app)))
        [card] = await replayed(app, client, "web:lead")
        assert card["question"].startswith("member a: approve tool call read_file(")

        assert await press(client) == 200
        async with asyncio.timeout(5):
            while not await results(app, "web:a"):
                await asyncio.sleep(0.02)
        [outcome] = await results(app, "web:a")
        assert "approved #1:" in outcome and "the notes" in outcome
        assert await app.store.load("web:lead") == []


async def test_only_the_owner_answers_never_a_message_between_sessions(
    tmp_path: Path, sock_path: Path
) -> None:
    provider = carding()
    provider.route("from session", [text_turn("read") for _ in range(3)])
    # The leader's turn on the stop notice the member's parked card sends it.
    provider.route("from chief]", [text_turn("noted") for _ in range(3)])
    for thread, to in (("LEAD", "web:a"), ("OTHER", "web:lead")):
        provider.route(
            f"{thread}-GO",
            [tool_turn("send_msg", {"to": to, "text": "yes 1"}), text_turn("sent")],
        )
    async with web_squad(
        tmp_path, sock_path, provider, gate_approved=("send_msg",)
    ) as (app, client):
        await member_wakes(app)
        await app.store.ensure_session("web:other", "web")
        for thread, text, to in (
            ("web:lead", "LEAD-GO", "web:a"),
            ("web:other", "OTHER-GO", "web:lead"),
        ):
            await app.dispatcher.handle(Message("web", SYSTEM, thread, text))
            # Past the member's stop notice, which the leader gets first.
            async with asyncio.timeout(5):
                while not [
                    m for m in await mail_in(app, to) if "yes 1" in m["content"]
                ]:
                    await asyncio.sleep(0.02)
            assert "yes 1" in (await mail_in(app, to))[-1]["content"]
        # Nor does the bare text, from anyone but the owner.
        await app.dispatcher.handle(Message("web", "peer", "web:lead", "yes 1"))
        assert [card.id for card in cards(app)] == [1]
        assert await app.cron_service.list_enabled() == []
        assert await press(client, "no") == 200


@pytest.mark.parametrize(
    ("change", "shown_in", "question"),
    [
        ("/squad leader site b", "web:b", TAG),
        ("/squad leader site a", "web:a", TAG.removeprefix("member a: ")),
        ("/squad remove site a", "web:a", TAG.removeprefix("member a: ")),
        ("/squad delete site", "web:a", TAG.removeprefix("member a: ")),
    ],
    ids=["new-leader", "promoted", "removed", "squad-deleted"],
)
async def test_an_open_card_follows_the_squad_and_is_answered_in_its_new_place(
    tmp_path: Path, sock_path: Path, change: str, shown_in: str, question: str
) -> None:
    provider = carding()
    provider.route("You now lead squad", [text_turn("leading")])
    async with web_squad(tmp_path, sock_path, provider, "b") as (app, client):
        await member_wakes(app)
        old, new = app.hub.listen("web:lead"), app.hub.listen(shown_in)
        await on_web(app, change, "web:main")
        [gone] = [f for f in _drain(old) if f["type"] == "approval_resolved"]
        assert gone["id"] == 1 and gone["thread"] == "web:lead"
        [live] = [f for f in _drain(new) if f["type"] == "approval"]
        assert live["thread"] == shown_in and live["question"].startswith(question)
        app.hub.drop(old)
        app.hub.drop(new)
        assert await replayed(app, client, "web:lead") == []
        assert len(await replayed(app, client, shown_in)) == 1

        # Typed on a phone: by now only the new thread's "yes 1" is an answer.
        def typed(thread: str) -> Message:
            return Message("web", "owner", thread, "yes 1")

        assert not app.dispatcher.resolve_approval(typed("web:lead"))
        assert app.dispatcher.resolve_approval(typed(shown_in))
        async with asyncio.timeout(5):
            while not await results(app, "web:a"):
                await asyncio.sleep(0.02)
        assert len(await app.cron_service.list_enabled()) == 1


def _drain(frames: asyncio.Queue[dict[str, Any]]) -> list[dict[str, Any]]:
    return [frames.get_nowait() for _ in range(frames.qsize())]
