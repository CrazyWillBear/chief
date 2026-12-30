"""A chat with others as a squad member, through the real daemon on iMessage.

Messages.app is the only device fake: its chat database and its sends. The owner
acts from the web, as on the squad page, and the model is scripted.
"""

import asyncio
import json
from collections.abc import Callable
from pathlib import Path

import pytest
from sqlalchemy import select

from chief.adapters.base import SYSTEM, Message
from chief.boot.app import App
from chief.persistence.models import PeerMessageRow
from tests.adapters.test_imessage import OWNER
from tests.boot.test_app import web_cockpit
from tests.boot.test_imessage_approvals_boot import fake_messages
from tests.fakes import FakeProvider, text_turn, tool_turn
from tests.peers.test_peers import STRANGER
from tests.squads.test_squad_cards import form
from tests.squads.test_squad_daemon import wakes_done

LEAD = "web:lead"
LEAD_GO = "LEAD-GO"
STRANGER_TASK = "STRANGER-TASK"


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
        await form(app)
        await app.store.ensure_session(STRANGER, "imessage")
        watching = app.hub.listen(STRANGER)
        off = {"squad": "site", "talk": False}
        assert (await client.post("/squads/members-talk", json=off)).status_code == 200
        first = {"squad": "site", "session": STRANGER, "message": "STRANGER-GO hi"}
        assert (await client.post("/squads/add", json=first)).status_code == 200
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
        await form(app)
        await app.store.ensure_session(STRANGER, "imessage")
        off = {"squad": "site", "talk": False}
        assert (await client.post("/squads/members-talk", json=off)).status_code == 200
        joined = {"squad": "site", "session": STRANGER}
        assert (await client.post("/squads/add", json=joined)).status_code == 200
        await app.dispatcher.handle(Message("web", SYSTEM, LEAD, LEAD_GO))
        # The leader's own calls carry LEAD_GO too; the member's do not.
        await until(lambda: any(_member_call(c) for c in provider.calls))
        await wakes_done(app)
        # One stop notice, stored as the stranger's untrusted words, not as a peer's.
        notices = await mail_between(app, STRANGER, LEAD)
        assert [n.sender_label for n in notices] == [SYSTEM]
        assert "[untrusted content " in notices[0].text
