"""A chat with others as a squad member, through the real daemon on iMessage.

Messages.app is the only device fake: its chat database and its sends. The owner
acts from the web, as on the squad page, and the model is scripted.
"""

import asyncio
import json
import time
from collections.abc import Callable
from pathlib import Path

import httpx
import pytest
from sqlalchemy import select

from chief.adapters.base import SYSTEM, Message
from chief.boot.app import App
from chief.hub import Frame
from chief.peers.envelope import CHIEF, PeerMessage, new_id
from chief.persistence.models import PeerMessageRow
from chief.provider.base import ToolCall
from chief.session_status import IDLE, WAITING
from chief.squads.text import short_name
from tests.adapters.test_imessage import OWNER
from tests.boot.test_app import web_cockpit
from tests.boot.test_imessage_approvals_boot import fake_messages
from tests.fakes import FakeProvider, Turn, text_turn, tool_turn
from tests.peers.test_peers import STRANGER, Ticks, always_here
from tests.squads.test_spend_daemon import charges, costed
from tests.squads.test_squad_cards import form, replayed
from tests.squads.test_squad_daemon import on_web, wakes_done
from tests.squads.test_squad_page_web import page_of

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


async def status_pushed(frames: asyncio.Queue[Frame], thread: str, status: str) -> None:
    """Wait until a status frame pushes the chat to this status."""
    seen: list[str] = []

    def arrived() -> bool:
        while not frames.empty():
            frame = frames.get_nowait()
            if frame.get("type") == "session_status" and frame["thread"] == thread:
                seen.append(frame["status"])
        return status in seen

    await until(arrived)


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


async def test_a_stranger_members_calls_and_wakes_are_charged_outside_the_squad(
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
        # The squad pays nothing; its chat with others pays the stranger's calls
        # and the leader's turn that the stranger's finish woke.
        page = await page_of(client, "site")
        assert page["spent"] == 0
        assert page["outside_spent"] == pytest.approx(0.5 + 0.6 + 0.4)
        # The leader's typed turns stay the squad's; the woken turn is charged
        # outside its squad (True).
        assert await charges(app, LEAD) == [(0.2, False), (0.3, False), (0.4, True)]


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


NOTE = "NOTE-"
TEXTS = 10


def _member_script(texts: int) -> list[Turn]:
    """One send to the leader per text: a tool call, then the reply to it."""
    turns: list[Turn] = []
    for n in range(1, texts + 1):
        turns.append(tool_turn("send_msg", {"to": LEAD, "text": f"{NOTE}{n}"}))
        turns.append(text_turn("sent"))
    return turns


def _leader_turn(call: object) -> bool:
    """Whether a model call is the leader's turn that reads a member's note."""
    text = json.dumps(call)
    return NOTE in text and STRANGER_IN not in text


def _leader_turns(provider: FakeProvider) -> list[object]:
    return [call for call in provider.calls if _leader_turn(call)]


def _member_chat_provider() -> FakeProvider:
    provider = FakeProvider([])
    # First match wins: the member's turns carry STRANGER_IN, the leader's wakes
    # carry NOTE but not that, and the leader's typed turn carries only LEAD_GO.
    provider.route(STRANGER_IN, _member_script(TEXTS))
    provider.route(NOTE, [text_turn("noted") for _ in range(TEXTS)])
    provider.route(LEAD_GO, [text_turn("ok")])
    return provider


async def test_a_member_writing_after_every_text_wakes_its_leader_six_times(
    tmp_path: Path, sock_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store, _sent = fake_messages(tmp_path, monkeypatch)
    provider = _member_chat_provider()
    conf = {**imessage(store.path), "gate_approved": ("send_msg",)}
    async with web_cockpit(tmp_path, sock_path, provider, **conf) as (
        app,
        client,
        _frames,
    ):
        await join_stranger(app, client)
        always_here(STRANGER, LEAD)
        await app.dispatcher.handle(Message("web", SYSTEM, LEAD, LEAD_GO))
        await wakes_done(app)
        frames = app.hub.listen()
        for _ in range(8):
            await stranger_wakes(app, STRANGER_IN)
        assert len(_leader_turns(provider)) == 6
        assert app.peers is not None
        router = app.peers.router
        # The last two notes wait, unread, from a member at its limit.
        assert await router.wake_limit.waiting() == {LEAD: [STRANGER]}
        await status_pushed(frames, LEAD, WAITING)
        # The squad page names the same member the leader's status does.
        page = await page_of(client, "site")
        assert page["mail_waiting"] == [short_name(STRANGER)]
        listed = await app.statuses.listing({LEAD: None})
        assert listed[LEAD] == (WAITING, f"mail from {short_name(STRANGER)} is waiting")
        await router.wake_limit.tick()
        await wakes_done(app)
        assert len(_leader_turns(provider)) == 6  # still an hour from the oldest wake
        channel = await app.store.channel(LEAD)
        assert channel is not None
        # A refused quiet notice re-reads an open squad page, so it shows the mail.
        page_frames = app.hub.listen()
        quiet = PeerMessage(new_id(), f"{STRANGER} (quiet)", LEAD, "QUIET")
        await router.deliver(quiet, channel, "QUIET")
        sent = [page_frames.get_nowait() for _ in range(page_frames.qsize())]
        assert {"type": "activity", "thread": LEAD} in sent
        await wakes_done(app)
        assert len(_leader_turns(provider)) == 6
        # A held call's notice is never held: it wakes the leader at once, reading
        # the notes that wait.
        gated = PeerMessage(new_id(), f"{STRANGER} (gated call #1)", LEAD, "GATED")
        await router.deliver(gated, channel, "GATED")
        await wakes_done(app)
        turns = _leader_turns(provider)
        assert len(turns) == 7
        assert f"{NOTE}7" in json.dumps(turns[-1]) and f"{NOTE}8" in json.dumps(
            turns[-1]
        )


async def test_waiting_mail_is_read_together_an_hour_after_the_oldest_wake(
    tmp_path: Path, sock_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store, _sent = fake_messages(tmp_path, monkeypatch)
    provider = _member_chat_provider()
    conf = {**imessage(store.path), "gate_approved": ("send_msg",)}
    async with web_cockpit(tmp_path, sock_path, provider, **conf) as (
        app,
        client,
        _frames,
    ):
        await join_stranger(app, client)
        always_here(STRANGER, LEAD)
        await app.dispatcher.handle(Message("web", SYSTEM, LEAD, LEAD_GO))
        await wakes_done(app)
        for _ in range(8):
            await stranger_wakes(app, STRANGER_IN)
        assert len(_leader_turns(provider)) == 6
        assert app.peers is not None
        limit = app.peers.router.wake_limit
        listed = await app.statuses.listing({LEAD: None})
        assert listed[LEAD][0] == WAITING
        limit._clock = lambda: time.time() + 3601
        await limit.tick()
        await wakes_done(app)
        turns = _leader_turns(provider)
        assert len(turns) == 7  # exactly one more turn, reading both
        last = json.dumps(turns[-1])
        assert f"{NOTE}7" in last and f"{NOTE}8" in last
        assert await limit.waiting() == {}
        listed = await app.statuses.listing({LEAD: None})
        assert listed[LEAD] == (IDLE, "")


async def test_an_owners_notice_meanwhile_is_not_held(
    tmp_path: Path, sock_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store, _sent = fake_messages(tmp_path, monkeypatch)
    provider = _member_chat_provider()
    conf = {**imessage(store.path), "gate_approved": ("send_msg",)}
    async with web_cockpit(tmp_path, sock_path, provider, **conf) as (
        app,
        client,
        _frames,
    ):
        await join_stranger(app, client)
        always_here(STRANGER, LEAD)
        await app.dispatcher.handle(Message("web", SYSTEM, LEAD, LEAD_GO))
        await wakes_done(app)
        for _ in range(7):
            await stranger_wakes(app, STRANGER_IN)
        assert len(_leader_turns(provider)) == 6
        channel = await app.store.channel(LEAD)
        assert channel is not None
        assert app.peers is not None
        notice = PeerMessage(new_id(), CHIEF, LEAD, "APPROVED-BY-OWNER")
        await app.peers.router.deliver(notice, channel, "APPROVED-BY-OWNER")
        await wakes_done(app)
        turns = _leader_turns(provider)
        assert len(turns) == 7
        assert "APPROVED-BY-OWNER" in json.dumps(turns[-1])


async def test_a_tools_changed_note_meanwhile_is_not_held_or_counted(
    tmp_path: Path, sock_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store, _sent = fake_messages(tmp_path, monkeypatch)
    provider = _member_chat_provider()
    conf = {**imessage(store.path), "gate_approved": ("send_msg",)}
    async with web_cockpit(tmp_path, sock_path, provider, **conf) as (
        app,
        client,
        _frames,
    ):
        await join_stranger(app, client)
        always_here(STRANGER, LEAD)
        await app.dispatcher.handle(Message("web", SYSTEM, LEAD, LEAD_GO))
        await wakes_done(app)
        for _ in range(6):
            await stranger_wakes(app, STRANGER_IN)
        assert app.peers is not None
        router = app.peers.router
        limit = router.wake_limit
        # At the limit with every wake read: nothing waits yet.
        assert len(_leader_turns(provider)) == 6
        assert await limit.waiting() == {}
        calls = len(provider.calls)
        # A tools-changed note is a note: it wakes nothing and is not waiting mail,
        # though its member is at its limit now.
        await router.leave_note(PeerMessage(new_id(), STRANGER, LEAD, "TOOLS-CHANGED"))
        await wakes_done(app)
        assert len(provider.calls) == calls
        assert await limit.waiting() == {}
        # The leader reads it at its next turn.
        await app.dispatcher.handle(Message("web", SYSTEM, LEAD, LEAD_GO))
        await wakes_done(app)
        assert "TOOLS-CHANGED" in json.dumps(provider.calls[-1])


async def test_a_restart_wakes_once_for_waiting_mail_and_resets_the_count(
    tmp_path: Path, sock_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store, _sent = fake_messages(tmp_path, monkeypatch)
    provider = _member_chat_provider()
    conf = {**imessage(store.path), "gate_approved": ("send_msg",)}
    async with web_cockpit(tmp_path, sock_path, provider, **conf) as (
        app,
        client,
        _frames,
    ):
        await join_stranger(app, client)
        always_here(STRANGER, LEAD)
        await app.dispatcher.handle(Message("web", SYSTEM, LEAD, LEAD_GO))
        await wakes_done(app)
        for _ in range(8):
            await stranger_wakes(app, STRANGER_IN)
        assert len(_leader_turns(provider)) == 6
    async with web_cockpit(tmp_path, sock_path, provider, **conf) as (
        app,
        _client,
        _frames,
    ):
        assert app.peers is not None
        await app.peers.router.wake_unread()  # what boot does, once
        await wakes_done(app)  # that wake reads the two that waited
        assert len(_leader_turns(provider)) == 7
        assert f"{NOTE}8" in json.dumps(_leader_turns(provider)[-1])
        await stranger_wakes(app, STRANGER_IN)  # a fresh hour: admitted at once
        assert len(_leader_turns(provider)) == 8
