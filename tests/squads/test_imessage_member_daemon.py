"""A chat with others as a squad member, through the real daemon on iMessage.

Messages.app is the only device fake: its chat database and its sends. The owner
acts from the web, as on the squad page, and the model is scripted.
"""

import asyncio
import json
from collections.abc import Callable
from pathlib import Path

import httpx
import pytest
from sqlalchemy import select

from chief.adapters.base import SYSTEM, Message
from chief.boot.app import App
from chief.gate_held import held_notice
from chief.gate_text import call_text
from chief.persistence.models import PeerMessageRow
from chief.provider.base import ToolCall
from chief.tools import ToolContext
from tests.adapters.test_imessage import OWNER
from tests.boot.test_app import web_cockpit
from tests.boot.test_imessage_approvals_boot import fake_messages
from tests.fakes import FakeProvider, text_turn, tool_turn
from tests.peers.test_peers import STRANGER, Ticks
from tests.squads.test_spend_daemon import charges, costed
from tests.squads.test_squad_cards import form, replayed
from tests.squads.test_squad_daemon import on_web, wakes_done

LEAD = "web:lead"
LEAD_GO = "LEAD-GO"
STRANGER_TASK = "STRANGER-TASK"
STRANGER_IN = "STRANGER-IN"
REPLY_CARD = f"member {STRANGER}: approve tool call reply("


async def until(predicate: Callable[[], bool]) -> None:
    async def poll() -> None:
        while not predicate():
            await asyncio.sleep(0.02)

    await asyncio.wait_for(poll(), timeout=5)


def imessage(store_path: Path) -> dict[str, object]:
    return {
        "imessage_enabled": True,
        "imessage_owner_handles": (OWNER,),
        "imessage_db_path": store_path,
        "imessage_poll_seconds": 0.05,
    }


async def join_stranger(
    app: App, client: httpx.AsyncClient, message: str | None = None
) -> None:
    """Make web:lead lead a squad that takes a chat with others, members talk off."""
    await form(app)
    await app.store.ensure_session(STRANGER, "imessage")
    off = {"squad": "site", "talk": False}
    assert (await client.post("/squads/members-talk", json=off)).status_code == 200
    joined: dict[str, str] = {"squad": "site", "session": STRANGER}
    if message is not None:
        joined["message"] = message
    assert (await client.post("/squads/add", json=joined)).status_code == 200


async def stranger_wakes(app: App, text: str) -> None:
    """Wake the member with the stranger's words, as its chat delivers them."""
    ticks = Ticks(app)
    await app.dispatcher.handle(Message("imessage", SYSTEM, STRANGER, text))
    await ticks.wait(STRANGER)
    await wakes_done(app)


async def test_a_chat_with_others_gets_its_first_message_on_its_own_channel(
    tmp_path: Path, sock_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store, _sent = fake_messages(tmp_path, monkeypatch)
    provider = FakeProvider([])
    provider.route("STRANGER-GO", [text_turn("hello")])
    async with web_cockpit(tmp_path, sock_path, provider, **imessage(store.path)) as (
        app,
        client,
        _frames,
    ):
        watching = app.hub.listen(STRANGER)
        await join_stranger(app, client, "STRANGER-GO hi")
        await until(lambda: any("STRANGER-GO" in json.dumps(c) for c in provider.calls))
        await wakes_done(app)
        # Each finished turn ticks with the channel it ran on.
        ticks = []
        while not watching.empty():
            frame = watching.get_nowait()
            if frame.get("type") == "tick":
                ticks.append(frame["channel"])
        assert ticks == ["imessage"]
        offered = [
            {spec.name for spec in specs}
            for specs, call in zip(provider.tool_specs, provider.calls, strict=True)
            if "STRANGER-GO" in json.dumps(call)
        ]
        assert offered and "reply" in offered[0] and "shell" not in offered[0]


def _member_call(call: object) -> bool:
    """Whether a model call is the member's own turn, not the leader's."""
    text = json.dumps(call)
    return STRANGER_TASK in text and LEAD_GO not in text


async def mail_between(app: App, sender: str, recipient: str) -> list[PeerMessageRow]:
    """Every saved message from one session to another, read or not."""
    async with app.store._factory() as db:
        rows = await db.scalars(
            select(PeerMessageRow).where(
                PeerMessageRow.sender == sender, PeerMessageRow.recipient == recipient
            )
        )
        return list(rows)


async def test_a_stranger_members_stop_notice_reaches_its_leader_as_untrusted(
    tmp_path: Path, sock_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store, _sent = fake_messages(tmp_path, monkeypatch)
    provider = FakeProvider([])
    # The leader's route comes first: its later turns still carry LEAD_GO.
    provider.route(
        LEAD_GO,
        [
            tool_turn("send_msg", {"to": STRANGER, "text": STRANGER_TASK}),
            text_turn("sent"),
            text_turn("noted"),
        ],
    )
    provider.route(STRANGER_TASK, [text_turn("hello")])
    conf = {**imessage(store.path), "gate_approved": ("send_msg",)}
    async with web_cockpit(tmp_path, sock_path, provider, **conf) as (
        app,
        client,
        _frames,
    ):
        await join_stranger(app, client)
        await app.dispatcher.handle(Message("web", SYSTEM, LEAD, LEAD_GO))
        # The leader's own calls carry LEAD_GO too; the member's do not.
        await until(lambda: any(_member_call(c) for c in provider.calls))
        await wakes_done(app)
        # One stop notice, stored as the stranger's untrusted words, not as a peer's.
        notices = await mail_between(app, STRANGER, LEAD)
        assert [n.sender_label for n in notices] == [SYSTEM]
        assert "[untrusted content " in notices[0].text


async def test_a_stranger_members_calls_and_the_turns_it_wakes_are_not_charged(
    tmp_path: Path, sock_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store, _sent = fake_messages(tmp_path, monkeypatch)
    provider = FakeProvider([])
    send = ToolCall("t1", "send_msg", {"to": STRANGER, "text": STRANGER_TASK})
    provider.route(
        LEAD_GO,
        [
            costed(0.2, "", send),
            costed(0.3, "sent"),
            costed(0.4, "noted"),
            costed(0.7, "fine"),
        ],
    )
    # Registered first: the stranger's second turn also carries STRANGER_TASK.
    provider.route(STRANGER_IN, [costed(0.6, "again")])
    provider.route(STRANGER_TASK, [costed(0.5, "hello")])
    conf = {**imessage(store.path), "gate_approved": ("send_msg",)}
    async with web_cockpit(tmp_path, sock_path, provider, **conf) as (
        app,
        client,
        _frames,
    ):
        await join_stranger(app, client)
        await app.dispatcher.handle(Message("web", SYSTEM, LEAD, LEAD_GO))
        await until(lambda: any(_member_call(c) for c in provider.calls))
        await wakes_done(app)
        # The stranger's finished turn wakes its leader; neither is the squad's cost.
        assert len(await mail_between(app, STRANGER, LEAD)) == 1
        await stranger_wakes(app, STRANGER_IN)
        assert await charges(app, STRANGER) == [(0.5, False), (0.6, False)]
        # The leader's typed turn and the turn the stranger's finish woke, uncharged.
        leader = await charges(app, LEAD)
        assert [cost for cost, _ in leader[:3]] == [0.2, 0.3, 0.4]
        assert not any(charged for _, charged in leader)


async def test_a_stranger_members_held_call_reaches_its_leader_as_untrusted(
    tmp_path: Path, sock_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store, _sent = fake_messages(tmp_path, monkeypatch)
    provider = FakeProvider([text_turn("noted")])
    async with web_cockpit(tmp_path, sock_path, provider, **imessage(store.path)) as (
        app,
        client,
        _frames,
    ):
        await join_stranger(app, client)
        call = ToolCall("c", "write_file", {"path": "out.txt", "content": "x"})
        broker = app.dispatcher._approvals
        assert broker is not None
        # What the gate does with the stranger's tripped call, without a judge to trip.
        card = await broker.park(
            STRANGER,
            lambda number: f"approve #{number}",
            app.cards.sender(
                ToolContext(STRANGER, "imessage"), held_notice(call, "leak")
            ),
            call=call_text(call),
        )
        assert card.held and card.shown_in == LEAD
        await wakes_done(app)
        # The leader's copy of the call is the stranger's words, so it is framed.
        told = [
            n.text for n in await mail_between(app, f"{STRANGER} (gated call #1)", LEAD)
        ]
        assert len(told) == 1
        assert "[untrusted content " in told[0]


def stranger_replies() -> FakeProvider:
    provider = FakeProvider([])
    provider.route(
        STRANGER_IN,
        [tool_turn("reply", {"text": "hi"}), text_turn("asked"), text_turn("noted")],
    )
    return provider


async def test_a_stranger_members_reply_card_shows_in_its_leaders_chat(
    tmp_path: Path, sock_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store, _sent = fake_messages(tmp_path, monkeypatch)
    conf = imessage(store.path)
    async with web_cockpit(tmp_path, sock_path, stranger_replies(), **conf) as (
        app,
        client,
        _frames,
    ):
        await join_stranger(app, client)
        await stranger_wakes(app, STRANGER_IN)
        [card] = await replayed(app, client, LEAD)
        assert card["thread"] == LEAD and card["question"].startswith(REPLY_CARD)
        assert await replayed(app, client, "web:main") == []


async def test_a_stranger_members_reply_card_shows_in_the_proxys_chat(
    tmp_path: Path, sock_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store, _sent = fake_messages(tmp_path, monkeypatch)
    conf = imessage(store.path)
    async with web_cockpit(tmp_path, sock_path, stranger_replies(), **conf) as (
        app,
        client,
        _frames,
    ):
        await join_stranger(app, client)
        await app.store.ensure_session("web:main", "web")
        assert "through main" in await on_web(app, "/proxy web:main", LEAD)
        await stranger_wakes(app, STRANGER_IN)
        [card] = await replayed(app, client, "web:main")
        assert card["question"].startswith(REPLY_CARD)
        assert await replayed(app, client, LEAD) == []


async def test_proxy_on_sends_a_stranger_members_card_to_the_owners_imessage(
    tmp_path: Path, sock_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # With iMessage on, the owner's primary surface is their iMessage thread.
    store, sent = fake_messages(tmp_path, monkeypatch)
    conf = imessage(store.path)
    async with web_cockpit(tmp_path, sock_path, stranger_replies(), **conf) as (
        app,
        client,
        _frames,
    ):
        await join_stranger(app, client)
        await on_web(app, "/proxy on", LEAD)
        await stranger_wakes(app, STRANGER_IN)
        [card] = sent
        assert card.startswith(REPLY_CARD)
        assert await replayed(app, client, "web:main") == []
