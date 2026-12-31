"""iMessage adapter over a fake chat.db: cursor, mapping, echo, send."""

import asyncio
import json
import os
import sqlite3
import threading
import time
from collections.abc import Awaitable, Callable, Sequence
from datetime import UTC, datetime
from functools import partial
from pathlib import Path
from typing import Any
from uuid import uuid4

import pytest

from chief.adapters import imessage, imessage_held, imessage_store
from chief.adapters.base import Inject, Message, Requeue
from chief.adapters.imessage import HELD, PROBLEM, IMessageAdapter
from chief.adapters.imessage_attachments import ImageStash, Labelled
from chief.adapters.imessage_held import HeldText, HeldTexts
from chief.adapters.imessage_send import SEND_TEXT_SCRIPT, TIMED_OUT, UNREACHABLE
from chief.adapters.imessage_store import GroupChat, group_chats, open_ro
from chief.agent.chat_reply import register_reply_tool
from chief.agent.restart_gate import NullTicket, RestartBoundary, TurnTicket
from chief.agent.squad_link import NoSquads
from chief.agent.text_owner import Unconfirmed
from chief.approvals import Answer, Approval, ApprovalBroker, Card
from chief.dispatch import Dispatcher
from chief.handover import DESKTOP_CLOSED
from chief.persistence import stopping
from chief.persistence.store import MessageStore
from chief.policy import owner_audience
from chief.provider.base import ProviderError, ToolCall
from chief.recipients import REPLY
from chief.restart.controller import RestartController
from chief.restart.inflight import InflightLog
from chief.tools import ToolContext, ToolRegistry
from tests.fakes import CapturingAdapter, FakeProvider, text_turn
from tests.node_js import needs_node, run_js
from tests.restart.test_inflight import boot, leftovers, make_dispatcher, msg
from tests.test_dispatch import (
    FailingSend,
    HangingSend,
    make_manager,
    make_restarting_manager,
)

OWNER = "+15550001111"
CHIEF = "chief@example.com"  # chief's own Apple ID handle
# chat.db counts from here, not from 1970 (written out so a wrong constant in
# the adapter cannot also be the test's expectation).
APPLE_EPOCH = datetime(2001, 1, 1, tzinfo=UTC).timestamp()

# A real streamtyped attributedBody blob from a macOS chat.db (is_from_me=1,
# text column NULL). Decodes to "I’ll take the edi too" (curly apostrophe).
SENT_BODY = bytes.fromhex(
    "040b73747265616d747970656481e803840140848484124e534174747269627574"
    "6564537472696e67008484084e534f626a656374008592848484084e5353747269"
    "6e67019484012b1749e280996c6c2074616b65207468652065646920746f6f8684"
    "0269490115928484840c4e5344696374696f6e617279009484016901928496961d"
    "5f5f6b494d4d657373616765506172744174747269627574654e616d6586928484"
    "84084e534e756d626572008484074e5356616c7565009484012a84999900868686"
)

SCHEMA = """
CREATE TABLE handle (ROWID INTEGER PRIMARY KEY, id TEXT);
CREATE TABLE message (
    ROWID INTEGER PRIMARY KEY, handle_id INTEGER, text TEXT,
    is_from_me INTEGER DEFAULT 0, associated_message_type INTEGER DEFAULT 0,
    attributedBody BLOB, date INTEGER DEFAULT 0, date_read INTEGER DEFAULT 0,
    guid TEXT UNIQUE NOT NULL,
    associated_message_guid TEXT, thread_originator_guid TEXT
);
CREATE TABLE chat (
    ROWID INTEGER PRIMARY KEY, style INTEGER, room_name TEXT,
    chat_identifier TEXT, display_name TEXT
);
CREATE TABLE chat_message_join (message_id INTEGER, chat_id INTEGER);
CREATE TABLE chat_handle_join (chat_id INTEGER, handle_id INTEGER);
"""


class FakeStore:
    """A chat.db lookalike the adapter polls."""

    def __init__(self, path: Path) -> None:
        self.path = path
        with sqlite3.connect(path) as conn:
            conn.executescript(SCHEMA)

    def add_group(self, chat: str, name: str | None, handles: Sequence[str]) -> None:
        """Insert one group chat (style 43) with its participants.

        Each call adds a chat row, as Messages keeps one per service, so calling it
        twice with one ``chat`` gives two rows. ``name`` is the chat's display name,
        None for an unnamed group.
        """
        with sqlite3.connect(self.path) as conn:
            chat_id = conn.execute(
                "INSERT INTO chat (style, room_name, chat_identifier, display_name) "
                "VALUES (43, 'room', ?, ?)",
                (chat, name),
            ).lastrowid
            for handle in handles:
                found = conn.execute(
                    "SELECT ROWID FROM handle WHERE id = ?", (handle,)
                ).fetchone()
                handle_id = (
                    found[0]
                    if found
                    else conn.execute(
                        "INSERT INTO handle (id) VALUES (?)", (handle,)
                    ).lastrowid
                )
                conn.execute(
                    "INSERT INTO chat_handle_join (chat_id, handle_id) VALUES (?, ?)",
                    (chat_id, handle_id),
                )

    def add_message(
        self,
        sender: str,
        text: str,
        *,
        from_me: int = 0,
        tapback: int = 0,
        group: bool = False,
        chat: str | None = None,
        body: bytes | None = None,
        date: int | None = 0,
        date_read: int = 0,
        guid: str | None = None,
        target: str | None = None,
        origin: str | None = None,
    ) -> None:
        """Insert one message, optionally in a direct chat (``chat`` =
        the chat_identifier) or a group. With ``group=True`` ``chat`` names
        the room, so repeated calls land in one group thread. ``body`` sets
        attributedBody — where modern macOS can store the only copy, with
        ``text`` left empty. ``date`` is the row's timestamp (ns since
        2001-01-01), read for when the message was sent; ``None`` leaves the
        column NULL. ``date_read`` is when the other side read it, 0 for not
        yet. ``guid`` defaults to a fresh one per row; pass the same
        value into two stores to model the one message both accounts
        received. ``target``
        is the guid a tapback reacts to (``p:0/<GUID>`` or ``bp:<GUID>``);
        ``origin`` the guid a threaded reply answers."""
        with sqlite3.connect(self.path) as conn:
            row = conn.execute(
                "SELECT ROWID FROM handle WHERE id = ?", (sender,)
            ).fetchone()
            handle_id = (
                row[0]
                if row
                else conn.execute(
                    "INSERT INTO handle (id) VALUES (?)", (sender,)
                ).lastrowid
            )
            msg_id = conn.execute(
                "INSERT INTO message (handle_id, text, is_from_me, "
                "associated_message_type, attributedBody, date, date_read, guid, "
                "associated_message_guid, thread_originator_guid) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    handle_id,
                    text or None,
                    from_me,
                    tapback,
                    body,
                    date,
                    date_read,
                    guid or f"{self.path.name}-{uuid4()}",
                    target,
                    origin,
                ),
            ).lastrowid
            chat_id: int | None = None
            if group and chat is None:
                chat = "group;+;room"
            if chat is not None:
                style, room = (43, "room") if group else (45, None)
                found = conn.execute(
                    "SELECT ROWID FROM chat WHERE chat_identifier = ?", (chat,)
                ).fetchone()
                chat_id = (
                    found[0]
                    if found
                    else conn.execute(
                        "INSERT INTO chat (style, room_name, chat_identifier) "
                        "VALUES (?, ?, ?)",
                        (style, room, chat),
                    ).lastrowid
                )
            if chat_id is not None:
                conn.execute(
                    "INSERT INTO chat_message_join (message_id, chat_id) VALUES (?, ?)",
                    (msg_id, chat_id),
                )


async def _tell_nobody(text: str) -> bool:
    raise AssertionError(text)


async def _give_up_none(held: HeldText) -> bool:
    raise AssertionError(held)


class Harness:
    def __init__(self, tmp_path: Path) -> None:
        self.store = FakeStore(tmp_path / "chat.db")
        self.delivered: list[Message] = []
        self.jxa_calls: list[tuple[str, tuple[str, ...]]] = []
        self.cursor_path = tmp_path / "cursor"
        self.restart: RestartBoundary | None = None
        # Optional hook run inside on_message — a turn requesting a
        # restart is modelled by having it call ``controller.request()``.
        self.on_deliver: Callable[[Message], Awaitable[None]] | None = None
        # Optional poll-stage approval resolver (dispatcher.resolve_approval).
        self.resolve_approval: Callable[[Message], bool] | None = None
        # Optional poll-stage mid-turn injector (dispatcher.try_inject).
        self.inject: Inject | None = None
        # The owner's own chat.db, polled alongside chief's.
        self.owner_store: FakeStore | None = None
        self.self_handles: tuple[str, ...] = ()
        self.closed = False
        self.owner_handles: tuple[str, ...] = (OWNER,)
        self.told: list[str] = []  # not over iMessage
        self.jxa_result = "sent"
        self.stores_notices: list[bool] = []  # what the next ones say; then yes
        self.marks: list[tuple[str, float]] = []  # each read mark the adapter sent
        self.failing_marks: set[str] = set()  # handles whose mark raises

    def adapter(self) -> IMessageAdapter:
        async def on_message(message: Message, ticket: TurnTicket) -> None:
            self.delivered.append(message)
            if self.on_deliver is not None:
                await self.on_deliver(message)

        async def run_jxa(script: str, argv: tuple[str, ...]) -> str:
            self.jxa_calls.append((script, argv))
            return self.jxa_result

        async def tell_owner(text: str) -> bool:
            self.told.append(text)
            return self.stores_notices.pop(0) if self.stores_notices else True

        async def mark_read(thread: str, at: float) -> None:
            if thread in self.failing_marks:
                raise RuntimeError("read mark failed")
            self.marks.append((thread, at))

        return IMessageAdapter(
            on_message,
            db_path=self.store.path,
            cursor_path=self.cursor_path,
            owner_handles=self.owner_handles,
            mark_read=mark_read,
            run_jxa=run_jxa,
            restart=self.restart,
            resolve_approval=self.resolve_approval,
            inject=self.inject,
            owner_db_path=(None if self.owner_store is None else self.owner_store.path),
            self_handles=self.self_handles,
            closed=self.closed,
            state=self.cursor_path.parent / "state",
            tell_owner=tell_owner,
        )


async def test_with_the_desktop_closed_texts_wait_both_ways(tmp_path: Path) -> None:
    harness = Harness(tmp_path)
    first = harness.adapter()
    await first.start()
    await first.stop()
    harness.closed = True
    closed = harness.adapter()
    await closed.start()
    harness.store.add_message(OWNER, "are you there?")
    await closed.send(OWNER, "good morning")
    await closed.send(OWNER, "the backup failed")
    await closed.stop()
    assert (harness.delivered, harness.jxa_calls) == ([], [])
    harness.closed = False
    adapter = harness.adapter()
    await adapter.start()
    for _ in range(250):
        if harness.delivered and len(harness.jxa_calls) == 2:
            break
        await asyncio.sleep(0.02)
    await adapter.stop()
    assert [m.text for m in harness.delivered] == ["are you there?"]
    # Each says when chief wrote it: a reminder may come hours late.
    sent = [argv[1].split("] ") for _, argv in harness.jxa_calls]
    assert [text for _, text in sent] == ["good morning", "the backup failed"]
    assert all(when.startswith("[") for when, _ in sent)
    again = harness.adapter()
    await again.start()
    await asyncio.sleep(0.05)
    await again.stop()
    assert len(harness.jxa_calls) == 2


async def test_a_damaged_file_does_not_stop_later_texts(tmp_path: Path) -> None:
    (tmp_path / "held.json").write_text("")  # as a power cut can leave it
    held = HeldTexts(tmp_path / "held.json")
    held.add(OWNER, "later")
    sent: list[str] = []

    async def send(thread: str, text: str) -> None:
        sent.append(text)

    await held.send_all(send, _give_up_none)
    assert len(sent) == 1
    assert (tmp_path / "held.unreadable").exists()


async def test_unreadable_messages_turn_only_imessage_off(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A Mac update can take Full Disk Access away: the web page and the browser
    must stay. Losing the whole channel is said, never a silent no-op."""
    monkeypatch.setattr(imessage, "_RETRY_SECONDS", 0.02)
    harness = Harness(tmp_path)
    away = harness.store.path.rename(tmp_path / "away.db")
    adapter = harness.adapter()
    await adapter.start()
    problem = tmp_path / "state" / PROBLEM
    assert "unable to open database file" in problem.read_text()
    away.rename(harness.store.path)
    for _ in range(250):
        if not problem.exists():
            break
        await asyncio.sleep(0.02)
    await adapter.stop()  # its loop would race the poll below for the row
    harness.store.add_message(OWNER, "back again")
    await _tick(adapter)
    assert [m.text for m in harness.delivered] == ["back again"]


async def test_a_held_text_that_fails_holds_up_no_other(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "held.json"
    for text in ("one", "bad", "two"):
        HeldTexts(path).add(OWNER, text)
    sent: list[str] = []
    lost: list[HeldText] = []

    async def send(thread: str, text: str) -> None:
        if text.endswith("bad"):
            raise RuntimeError("Messages says no")
        sent.append(text.split("] ")[1])

    heard = False

    async def give_up(held: HeldText) -> bool:
        lost.append(held)
        return heard

    for _ in range(2):
        assert not await HeldTexts(path).send_all(send, give_up)
        assert (sent, lost) == (["one", "two"], [])
    monkeypatch.setattr(imessage_held, "GIVE_UP_SECONDS", 0.0)
    # Kept until the owner was told of it.
    assert not await HeldTexts(path).send_all(send, give_up)
    heard = True
    assert await HeldTexts(path).send_all(send, give_up)
    assert [held.text.split("] ")[1] for held in lost] == ["bad", "bad"]
    assert await HeldTexts(path).send_all(send, _give_up_none)


async def test_a_held_text_messages_did_not_confirm_is_told_not_sent_again(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """It may be out: once too few beats every 30 seconds for a day."""
    monkeypatch.setattr(imessage, "_RETRY_SECONDS", 0.02)
    harness = Harness(tmp_path)
    harness.closed = True
    await harness.adapter().send(OWNER, "good morning")
    harness.closed = False
    harness.jxa_result = TIMED_OUT
    harness.stores_notices = [False, True]
    adapter = harness.adapter()
    await adapter.start()
    await asyncio.sleep(0.3)
    await adapter.stop()
    assert len(harness.jxa_calls) == 1
    first, second = harness.told  # again, as the first was not stored
    assert first == second
    assert "may not have gone out" in first and "good morning" in first
    assert await HeldTexts(tmp_path / "state" / imessage.HELD).send_all(
        adapter.send, _give_up_none
    )


async def test_an_unconfirmed_text_is_no_success_for_its_sender(tmp_path: Path) -> None:
    harness = Harness(tmp_path)
    harness.jxa_result = TIMED_OUT
    with pytest.raises(Unconfirmed, match="may not have gone out"):
        await harness.adapter().send(OWNER, "hi")


@needs_node
@pytest.mark.parametrize(
    ("step", "number", "outcome"),
    [
        ("none", 0, "sent"),
        ("send", -1712, TIMED_OUT),
        ("send", -1700, "raised"),
        # What an open "allow bash to control Messages" question gives: nothing was
        # sent, so it is tried again.
        ("accounts", -1712, "raised"),
    ],
)
def test_the_script_tells_a_timeout_from_a_failure(
    step: str, number: int, outcome: str
) -> None:
    """-1712 is what macOS answers when an app stays silent for two minutes."""
    said = run_js(
        f"""{SEND_TEXT_SCRIPT}
        const at = (step) => {{
          if (step === {json.dumps(step)})
            throw Object.assign(new Error("no"), {{ errorNumber: {number} }});
        }};
        const account = {{ id: () => "A", serviceType: () => "iMessage" }};
        global.Application = () => ({{
          accounts: () => {{ at("accounts"); return [account]; }},
          participants: () => [{{ id: () => "A:+1" }}],
          send: () => at("send"),
        }});
        let said;
        try {{ said = run(["+1", "hi"]); }} catch (e) {{ said = "raised"; }}
        process.stdout.write(JSON.stringify(said));"""
    )
    assert said == outcome


async def test_the_wait_between_tries_grows(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    harness = Harness(tmp_path)
    harness.closed = True
    await harness.adapter().send(OWNER, "good morning")
    harness.closed = False
    adapter = harness.adapter()
    waits: list[float] = []

    async def refuse(thread: str, text: str) -> None:
        raise RuntimeError("not signed in")

    async def sleep(seconds: float) -> None:
        waits.append(seconds)
        if len(waits) == 9:
            raise asyncio.CancelledError

    monkeypatch.setattr(adapter, "send", refuse)
    monkeypatch.setattr("chief.adapters.imessage.asyncio.sleep", sleep)
    with pytest.raises(asyncio.CancelledError):
        await adapter._send_held()
    assert waits == [30, 60, 120, 240, 480, 960, 1920, 3600, 3600]


async def test_the_owner_hears_elsewhere_of_a_text_that_never_went_out(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(imessage_held, "GIVE_UP_SECONDS", 0.0)
    harness = Harness(tmp_path)
    harness.closed = True
    await harness.adapter().send(OWNER, "the backup failed")
    harness.closed = False
    adapter = harness.adapter()

    async def refuse(thread: str, text: str) -> None:
        raise RuntimeError("not signed in")

    monkeypatch.setattr(adapter, "send", refuse)
    await adapter.start()
    for _ in range(250):
        if harness.told:
            break
        await asyncio.sleep(0.02)
    await adapter.stop()
    assert len(harness.told) == 1 and "the backup failed" in harness.told[0]


async def test_a_held_text_goes_only_to_who_is_the_owner_now(tmp_path: Path) -> None:
    """The handle may have been removed while the desktop was closed."""
    harness = Harness(tmp_path)
    harness.closed = True
    harness.owner_handles = (OWNER, "+15550002222")
    closed = harness.adapter()
    await closed.send(OWNER, "private")
    await closed.send("+15550002222", "for the new phone")
    harness.closed = False
    harness.owner_handles = ("+15550002222",)
    adapter = harness.adapter()
    await adapter.start()
    for _ in range(250):
        if harness.jxa_calls:
            break
        await asyncio.sleep(0.02)
    await adapter.stop()
    assert [argv[0] for _, argv in harness.jxa_calls] == ["+15550002222"]
    assert harness.told == []


async def _reply_from_a_stranger(harness: Harness) -> str:
    """Run chief's reply tool as a stranger's text, through the adapter's send."""
    registry = ToolRegistry()

    async def no_imsg(*argv: str) -> str:
        raise AssertionError(argv)

    register_reply_tool(
        registry,
        partial(owner_audience, owner_handles=harness.owner_handles),
        harness.adapter().send,
        no_imsg,
    )
    return await registry.dispatch(
        ToolCall(id="c1", name=REPLY, arguments={"text": "hi"}),
        ToolContext("+15559998888", "imessage"),
    )


async def test_with_the_desktop_closed_reply_says_it_did_not_send(
    tmp_path: Path,
) -> None:
    """A held text to anyone but the owner would be dropped later, unsaid."""
    harness = Harness(tmp_path)
    harness.closed = True
    result = await _reply_from_a_stranger(harness)
    assert result.startswith("error: reply did not send: ")
    assert DESKTOP_CLOSED in result
    assert not (tmp_path / "state" / HELD).exists()


async def test_a_handle_messages_cannot_reach_is_reported_as_not_sent(
    tmp_path: Path,
) -> None:
    harness = Harness(tmp_path)
    harness.jxa_result = UNREACHABLE
    result = await _reply_from_a_stranger(harness)
    assert result.startswith("error: reply did not send: ")
    assert "nothing was sent" in result
    assert len(harness.jxa_calls) == 1


async def test_first_boot_starts_at_head_no_replay(tmp_path: Path) -> None:
    harness = Harness(tmp_path)
    harness.store.add_message(OWNER, "ancient history")
    adapter = harness.adapter()
    await adapter.start()
    await adapter.stop()
    harness.store.add_message(OWNER, "fresh text")
    await adapter.poll_once()
    await adapter.drain()
    assert [m.text for m in harness.delivered] == ["fresh text"]


async def test_owner_maps_stranger_passes_echo_and_noise_skip(
    tmp_path: Path,
) -> None:
    harness = Harness(tmp_path)
    harness.store.add_message(OWNER, "hi chief")
    harness.store.add_message("+15559998888", "yo from a stranger")
    # chief's own reply to the owner.
    harness.store.add_message(OWNER, "hi yourself", from_me=1, chat=OWNER)
    harness.store.add_message(OWNER, "loved a message", tapback=2000)
    # chief's own text to someone else.
    harness.store.add_message("+15551112222", "sent copy", from_me=1)
    adapter = harness.adapter()
    await adapter.poll_once()
    await adapter.drain()
    assert [(m.sender, m.thread_key, m.text) for m in harness.delivered] == [
        ("owner", OWNER, "hi chief"),
        ("+15559998888", "+15559998888", "yo from a stranger"),
    ]
    assert all(m.channel == "imessage" for m in harness.delivered)


async def test_group_message_threads_on_the_chat_not_the_sender(
    tmp_path: Path,
) -> None:
    """A group is the one place sender and thread_key diverge: many people
    share one conversation, so monitors scope on the chat identifier."""
    harness = Harness(tmp_path)
    harness.store.add_message("+15557776666", "group chatter", group=True)
    adapter = harness.adapter()
    await adapter.poll_once()
    await adapter.drain()
    assert [(m.sender, m.thread_key, m.text) for m in harness.delivered] == [
        ("+15557776666", "group;+;room", "group chatter")
    ]


async def test_group_participants_share_one_thread_key(tmp_path: Path) -> None:
    harness = Harness(tmp_path)
    harness.store.add_message("+15557776666", "one", group=True)
    harness.store.add_message("+15554443333", "two", group=True)
    harness.store.add_message("+15557776666", "three", group=True, chat="other")
    adapter = harness.adapter()
    await adapter.poll_once()
    await adapter.drain()
    assert [(m.sender, m.thread_key) for m in harness.delivered] == [
        ("+15557776666", "group;+;room"),
        ("+15554443333", "group;+;room"),
        ("+15557776666", "other"),
    ]


async def test_group_sender_is_never_mapped_to_owner(tmp_path: Path) -> None:
    """Even when a group message carries an owner handle, it maps to the raw
    sender. Sender ``owner`` takes the dispatcher's owner path — a turn, then
    a reply to thread_key — and thread_key here is a group the one-to-one
    send path cannot address. Groups must stay on the stranger path."""
    harness = Harness(tmp_path)
    harness.store.add_message(OWNER, "owner talking in a group", group=True)
    adapter = harness.adapter()
    await adapter.poll_once()
    await adapter.drain()
    assert [(m.sender, m.thread_key) for m in harness.delivered] == [
        (OWNER, "group;+;room")
    ]


async def test_chief_own_group_send_never_polls_back(tmp_path: Path) -> None:
    """Chief texts a group out-of-band via the imsg CLI: its own send, which
    must never come back as a message to answer."""
    harness = Harness(tmp_path)
    harness.store.add_message(
        "+15557776666", "sent to the group", from_me=1, group=True
    )
    adapter = harness.adapter()
    await adapter.poll_once()
    await adapter.drain()
    assert harness.delivered == []


async def test_a_body_only_in_attributedbody_is_decoded(tmp_path: Path) -> None:
    """Modern macOS can leave text NULL and store the body only in
    attributedBody. A real blob must decode and dispatch, not get dropped."""
    harness = Harness(tmp_path)
    harness.store.add_message(OWNER, "", chat=OWNER, body=SENT_BODY)
    adapter = harness.adapter()
    await adapter.poll_once()
    await adapter.drain()
    assert [(m.sender, m.text) for m in harness.delivered] == [
        ("owner", "I’ll take the edi too"),
    ]


def chat_db_date(unix_seconds: float) -> int:
    """What ``message.date`` holds for a message sent at that moment."""
    return round((unix_seconds - APPLE_EPOCH) * 1e9)


async def poll_one_row(tmp_path: Path, date: int | None) -> tuple[float, float, float]:
    """Poll one owner text carrying ``date``: the clock before and after the
    poll, and the ``at`` of the message it delivered."""
    harness = Harness(tmp_path)
    harness.store.add_message(OWNER, "ping", chat=OWNER, date=date)
    adapter = harness.adapter()
    before = time.time()
    await adapter.poll_once()
    after = time.time()
    await adapter.drain()
    [message] = harness.delivered
    return before, message.at, after


async def test_a_row_polled_after_downtime_arrives_when_it_was_sent(
    tmp_path: Path,
) -> None:
    """The saved cursor makes the first poll after downtime read a backlog. Each
    row carries when it was sent, not when it was polled: that is the time its
    transcript stamp names, so a poll-time stamp turns the owner's "remind me in
    an hour" into a reminder hours late."""
    sent = time.time() - 90 * 60
    harness = Harness(tmp_path)
    harness.store.add_message(
        OWNER, "remind me in an hour", chat=OWNER, date=chat_db_date(sent)
    )
    harness.store.add_message(
        "+15557776666", "group chatter", group=True, date=chat_db_date(sent - 60)
    )
    adapter = harness.adapter()
    await adapter.poll_once()
    await adapter.drain()
    direct, group = harness.delivered
    assert direct.at == pytest.approx(sent, abs=0.001)
    assert group.at == pytest.approx(sent - 60, abs=0.001)


async def test_a_legacy_seconds_date_is_read_as_seconds(tmp_path: Path) -> None:
    """A store upgraded from before macOS 10.13 keeps its old rows' dates in
    seconds; read as nanoseconds they would be a moment after 2001."""
    sent = time.time() - 90 * 60
    _, at, _ = await poll_one_row(tmp_path, round(sent - APPLE_EPOCH))
    assert at == pytest.approx(sent, abs=1)


UNUSABLE_DATES: dict[str, Callable[[], int | None]] = {
    "missing": lambda: None,
    "unset": lambda: 0,
    "negative": lambda: -5_000_000_000,
    "tiny": lambda: 100,
    "from before iMessage existed": lambda: chat_db_date(
        datetime(2005, 6, 1, tzinfo=UTC).timestamp()
    ),
    "a minute ahead of this clock": lambda: chat_db_date(time.time() + 60),
    "a year in the future": lambda: chat_db_date(time.time() + 365 * 86400),
    "past any real date": lambda: 2**62,
}


@pytest.mark.parametrize(
    "make_date", UNUSABLE_DATES.values(), ids=UNUSABLE_DATES.keys()
)
async def test_an_unusable_date_falls_back_to_the_time_it_was_polled(
    tmp_path: Path, make_date: Callable[[], int | None]
) -> None:
    before, at, after = await poll_one_row(tmp_path, make_date())
    assert before <= at <= after


async def test_round_trip_reply_does_not_re_enter(
    tmp_path: Path,
) -> None:
    """The central mechanism. Chief's chat with the owner is an ordinary
    conversation whose chat_identifier IS the owner's handle: the owner's texts
    arrive is_from_me=0, chief's replies are is_from_me=1 in that same chat. A
    reply that polled back would read as owner input and loop. Driven through
    the real query against a real store."""
    harness = Harness(tmp_path)
    harness.store.add_message(OWNER, "hi chief", from_me=0, chat=OWNER)
    adapter = harness.adapter()
    await adapter.poll_once()
    await adapter.drain()
    assert [(m.sender, m.thread_key, m.text) for m in harness.delivered] == [
        ("owner", OWNER, "hi chief"),
    ]

    await adapter.send(OWNER, "hello back")
    assert harness.jxa_calls[0][1] == (OWNER, "hello back")

    # Chief's own reply as its store records it, then a second poll.
    harness.store.add_message(OWNER, "hello back", from_me=1, chat=OWNER)
    await adapter.poll_once()
    await adapter.drain()
    assert [m.text for m in harness.delivered] == ["hi chief"]


async def test_two_quick_identical_texts_are_two_messages(tmp_path: Path) -> None:
    harness = Harness(tmp_path)
    harness.store.add_message(OWNER, "ok", chat=OWNER, date=100)
    harness.store.add_message(OWNER, "ok", chat=OWNER, date=100)
    adapter = harness.adapter()
    await adapter.poll_once()
    await adapter.drain()
    assert [m.text for m in harness.delivered] == ["ok", "ok"]


async def test_the_owners_sends_to_others_are_ignored(
    tmp_path: Path,
) -> None:
    """Chief reads the owner's store too (monitors), so its poll sees the
    owner's outbound copies. Those are not messages to chief."""
    harness = Harness(tmp_path)
    harness.owner_store = FakeStore(tmp_path / "owner.db")
    harness.owner_store.add_message(
        "+15554443333", "hey friend", from_me=1, chat="+15554443333"
    )
    harness.owner_store.add_message("+15559998888", "yo from a stranger")
    adapter = harness.adapter()
    await adapter.poll_once()
    await adapter.drain()
    assert [m.text for m in harness.delivered] == ["yo from a stranger"]


async def test_cursor_persists_across_restarts(tmp_path: Path) -> None:
    harness = Harness(tmp_path)
    harness.store.add_message(OWNER, "first")
    adapter = harness.adapter()
    await adapter.poll_once()
    await adapter.drain()
    assert len(harness.delivered) == 1

    reborn = harness.adapter()
    await reborn.start()
    await reborn.stop()
    harness.store.add_message(OWNER, "second")
    await reborn.poll_once()
    await reborn.drain()
    assert [m.text for m in harness.delivered] == ["first", "second"]


async def test_restart_row_saves_cursor_before_restart_no_double_send(
    tmp_path: Path,
) -> None:
    """A row whose turn execs a restart. The cursor must be persisted BEFORE the
    execv, so re-polling after the (fake) restart does NOT re-deliver the row —
    otherwise chief answers the same message a second time (the double-send)."""
    harness = Harness(tmp_path)
    cursor_at_restart: list[str] = []
    controller = RestartController(
        lambda: cursor_at_restart.append(harness.cursor_path.read_text())
    )
    harness.restart = controller

    async def request_restart(message: Message) -> None:
        controller.request()

    harness.on_deliver = request_restart
    harness.store.add_message(OWNER, "restart please", chat=OWNER)

    adapter = harness.adapter()
    await adapter.poll_once()
    await adapter.drain()

    # Delivered once; the cursor was already durable when the restart fired.
    assert [m.text for m in harness.delivered] == ["restart please"]
    assert cursor_at_restart == [harness.cursor_path.read_text()]
    assert harness.cursor_path.read_text() != "0"

    # A fresh adapter (the reboot) resumes from the saved cursor: no re-poll.
    harness.restart = None
    harness.on_deliver = None
    reborn = harness.adapter()
    await reborn.start()
    await reborn.stop()
    await reborn.poll_once()
    await reborn.drain()
    assert [m.text for m in harness.delivered] == ["restart please"]


def restarting_harness(
    tmp_path: Path, store: MessageStore, restart: Callable[[], None]
) -> tuple[Harness, Dispatcher]:
    """The real dispatcher behind the FIFO; the first turn asks for a restart.

    It then fails, as chief itself texts the owner's thread only its own notices.
    """
    harness = Harness(tmp_path)
    harness.restart = controller = RestartController(restart)
    dispatcher = Dispatcher(
        make_restarting_manager(
            controller, store, ProviderError("proxy down"), text_turn("hello")
        ),
        restart=controller,
    )
    harness.on_deliver = lambda message: dispatcher.handle(message, fire_restart=False)
    harness.store.add_message(OWNER, "update", chat=OWNER)
    return harness, dispatcher


async def test_a_failed_send_still_fires_the_pending_restart_once(
    tmp_path: Path, store: MessageStore, caplog: pytest.LogCaptureFixture
) -> None:
    logged_at_exec: list[bool] = []
    harness, dispatcher = restarting_harness(
        tmp_path,
        store,
        lambda: logged_at_exec.append(
            f"imessage turn failed for {OWNER}" in caplog.text
            and "send failed" in caplog.text
        ),
    )
    failing = FailingSend()
    failing.name = "imessage"
    dispatcher.register(failing)
    adapter = harness.adapter()
    await adapter.poll_once()
    await asyncio.wait_for(adapter.drain(), 3)
    assert logged_at_exec == [True]

    other = CapturingAdapter("other")
    dispatcher.register(other)
    await asyncio.wait_for(
        dispatcher.handle(Message("other", "owner", "other:x", "hi")), 3
    )
    await adapter.stop()
    assert other.sent == [("other:x", "hello")]
    assert len(logged_at_exec) == 1


async def test_stopping_mid_turn_leaves_its_restart_unfired(
    tmp_path: Path, store: MessageStore
) -> None:
    fired: list[bool] = []
    harness, dispatcher = restarting_harness(
        tmp_path, store, lambda: fired.append(True)
    )
    hanging = HangingSend()
    hanging.name = "imessage"
    dispatcher.register(hanging)
    adapter = harness.adapter()
    await adapter.poll_once()
    await asyncio.wait_for(hanging.sending.wait(), 3)

    await adapter.stop()

    assert fired == []


async def test_a_restart_that_fails_leaves_the_worker_running(
    tmp_path: Path,
) -> None:
    harness = Harness(tmp_path)

    def failing_exec() -> None:
        raise OSError("exec failed")

    harness.restart = controller = RestartController(failing_exec)

    async def request_restart(message: Message) -> None:
        controller.request()

    harness.on_deliver = request_restart
    adapter = harness.adapter()
    for text in ("first", "second"):
        harness.store.add_message(OWNER, text, chat=OWNER)
        await adapter.poll_once()
        await asyncio.wait_for(adapter.drain(), 3)
    await adapter.stop()

    assert [m.text for m in harness.delivered] == ["first", "second"]


async def test_slow_thread_does_not_block_other_thread(tmp_path: Path) -> None:
    """A slow turn on one thread must not stall another thread's turn. Thread A
    blocks on a gate; thread B runs to completion and opens the gate — so B
    finishes before A, proving the two workers run concurrently."""
    harness = Harness(tmp_path)
    gate = asyncio.Event()
    order: list[str] = []

    async def on_deliver(message: Message) -> None:
        if message.thread_key == OWNER:
            await gate.wait()  # thread A stalls until B opens the gate
            order.append("A")
        else:
            order.append("B")
            gate.set()

    harness.on_deliver = on_deliver
    harness.store.add_message(OWNER, "slow", chat=OWNER)
    harness.store.add_message("+15559998888", "fast")
    adapter = harness.adapter()
    await adapter.poll_once()
    await adapter.drain()
    assert order == ["B", "A"]


async def test_same_thread_runs_in_arrival_order(tmp_path: Path) -> None:
    """Two messages on one thread run serially in arrival order (single FIFO
    worker per thread)."""
    harness = Harness(tmp_path)
    harness.store.add_message(OWNER, "first", chat=OWNER, date=1)
    harness.store.add_message(OWNER, "second", chat=OWNER, date=2)
    adapter = harness.adapter()
    await adapter.poll_once()
    await adapter.drain()
    assert [m.text for m in harness.delivered] == ["first", "second"]


async def test_approval_answer_bypasses_blocked_worker(tmp_path: Path) -> None:
    """A gated turn suspends its thread's FIFO worker awaiting the owner's
    approval. The answer arrives on the SAME thread — it must resolve at the
    poll stage (bypassing the busy worker), not queue behind the very turn it
    unblocks. Otherwise the thread deadlocks until the card times out."""
    harness = Harness(tmp_path)
    release = asyncio.Event()
    resolved: list[str] = []

    async def on_deliver(message: Message) -> None:
        if message.text == "run the tool":
            await release.wait()  # gated turn suspended awaiting approval

    def resolve_approval(message: Message) -> bool:
        if message.text == "yes":
            resolved.append(message.thread_key)
            release.set()  # the answer unblocks the suspended turn
            return True
        return False

    harness.on_deliver = on_deliver
    harness.resolve_approval = resolve_approval
    harness.store.add_message(OWNER, "run the tool", chat=OWNER, date=1)
    adapter = harness.adapter()
    await adapter.poll_once()  # enqueues the gated turn; worker now blocked

    harness.store.add_message(OWNER, "yes", chat=OWNER, date=2)
    # The answer resolves even though the worker is stuck on the earlier turn.
    await asyncio.wait_for(adapter.poll_once(), timeout=1.0)
    assert resolved == [OWNER]
    # The answer bypassed the worker (never delivered as a turn), and the
    # unblocked gated turn now completes.
    await asyncio.wait_for(adapter.drain(), timeout=1.0)
    assert [m.text for m in harness.delivered] == ["run the tool"]
    await adapter.stop()


async def test_owner_text_mid_turn_injects_ahead_of_the_busy_worker(
    tmp_path: Path,
) -> None:
    """Texting is interrupt-by-default: a message arriving while its thread's
    turn runs is offered to that turn at poll stage, never parked in the FIFO
    behind it. A leftover the turn never reached comes back through the FIFO."""
    harness = Harness(tmp_path)
    release = asyncio.Event()
    offered: list[str] = []
    requeue: list[Requeue] = []

    async def on_deliver(message: Message) -> None:
        await release.wait()  # the first turn is still running

    async def inject(message: Message, back: Requeue) -> bool:
        if message.text == "start":
            return False  # idle thread: no turn to take it, runs normally
        offered.append(message.text)
        requeue.append(back)
        return True

    harness.on_deliver = on_deliver
    harness.inject = inject
    harness.store.add_message(OWNER, "start", chat=OWNER, date=1)
    adapter = harness.adapter()
    await adapter.poll_once()
    harness.store.add_message(OWNER, "actually wait", chat=OWNER, date=2)
    await asyncio.wait_for(adapter.poll_once(), timeout=1.0)
    assert offered == ["actually wait"]
    release.set()
    await adapter.drain()
    assert [m.text for m in harness.delivered] == ["start"]
    leftover = Message(
        channel="imessage", sender="owner", thread_key=OWNER, text="actually wait"
    )
    requeue[0](leftover, NullTicket())  # the turn ended before a tool boundary
    await adapter.drain()
    assert [m.text for m in harness.delivered] == ["start", "actually wait"]
    await adapter.stop()


@pytest.mark.parametrize("dies", [False, True], ids=["fails", "cancelled"])
async def test_a_text_survives_a_lost_squad_lookup_mid_turn(
    store: MessageStore, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, dies: bool
) -> None:
    """The iMessage cursor is already past the text when the lookup runs."""
    monkeypatch.setattr(stopping, "STOP_LIMIT", 0.05)  # the hung lookup never ends
    looking = asyncio.Event()

    class LostLookup(NoSquads):
        async def typing_refusal(self, thread_key: str) -> str | None:
            looking.set()
            if dies:
                await asyncio.Event().wait()
            raise sqlite3.OperationalError("disk I/O error")

    provider = FakeProvider([text_turn("never arrives")])
    provider.gate = asyncio.Event()
    dispatcher, _ = make_dispatcher(provider, store, InflightLog(tmp_path))
    turn = asyncio.create_task(dispatcher.handle(msg("long job", thread=OWNER)))
    await provider.entered.wait()
    dispatcher._manager.set_squads(LostLookup())
    queued: list[str] = []

    async def on_message(message: Message, ticket: TurnTicket) -> None:
        queued.append(message.text)

    texts = FakeStore(tmp_path / "chat.db")
    texts.add_message(OWNER, "also this")
    adapter = IMessageAdapter(
        on_message,
        db_path=texts.path,
        cursor_path=tmp_path / "cursor",
        owner_handles=(OWNER,),
        state=tmp_path / "state",
        tell_owner=_tell_nobody,
        inject=dispatcher.try_inject,
        track=dispatcher.track,
    )
    poll = asyncio.create_task(adapter.poll_once())
    async with asyncio.timeout(2):
        await looking.wait()
    if dies:
        poll.cancel()
    await asyncio.gather(poll, return_exceptions=True)
    await adapter.drain()
    await adapter.stop()
    turn.cancel()
    await asyncio.gather(turn, return_exceptions=True)

    assert queued == ([] if dies else ["also this"])
    assert leftovers(tmp_path) == [("long job", True), ("also this", False)]


class HeldLabel(ImageStash):
    """A stash whose label step waits: a row is past the cursor, not yet queued."""

    def __init__(self, folder: Path) -> None:
        super().__init__(folder)
        self.reached, self.release = asyncio.Event(), threading.Event()
        self._loop = asyncio.get_running_loop()

    def label(self, db_path: Path, rowid: int, text: str, owner: bool) -> Labelled:
        self._loop.call_soon_threadsafe(self.reached.set)
        assert self.release.wait(10)
        return super().label(db_path, rowid, text, owner)


def _wired(
    texts: FakeStore,
    tmp_path: Path,
    dispatcher: Dispatcher,
    stash: ImageStash | None = None,
) -> IMessageAdapter:
    """An adapter on a real dispatcher, as the app wires it."""

    async def run_jxa(script: str, argv: tuple[str, ...]) -> str:
        return "sent"

    adapter = IMessageAdapter(
        lambda m, t: dispatcher.handle(m, fire_restart=False, ticket=t),
        db_path=texts.path,
        cursor_path=tmp_path / "cursor",
        owner_handles=(OWNER,),
        state=tmp_path / "state",
        tell_owner=_tell_nobody,
        run_jxa=run_jxa,
        inject=dispatcher.try_inject,
        track=dispatcher.track,
        stash=stash,
    )
    dispatcher.register(adapter)
    return adapter


async def test_a_stop_queues_the_row_in_hand_and_the_next_start_runs_it_once(
    store: MessageStore, tmp_path: Path
) -> None:
    texts = FakeStore(tmp_path / "chat.db")
    texts.add_message(OWNER, "first")
    texts.add_message(OWNER, "second")
    (tmp_path / "cursor").write_text("0")
    stash = HeldLabel(tmp_path / "stash")
    dispatcher, _ = make_dispatcher(FakeProvider([]), store, InflightLog(tmp_path))
    adapter = _wired(texts, tmp_path, dispatcher, stash)
    await adapter.start()
    async with asyncio.timeout(5):
        await stash.reached.wait()
    assert (tmp_path / "cursor").read_text() == "1"

    await dispatcher.aclose()
    poll = adapter._tasks[0]
    stop = asyncio.create_task(adapter.stop())
    async with asyncio.timeout(5):
        await asyncio.wait({poll})  # the stop has reached the poll loop
        stash.release.set()
        await stop
    await dispatcher.finish()
    assert leftovers(tmp_path) == [("first", False)]
    assert (tmp_path / "cursor").read_text() == "1"  # it takes no further row

    log = InflightLog(tmp_path)
    provider = FakeProvider([text_turn("one"), text_turn("two")])
    dispatcher, _ = make_dispatcher(provider, store, log)
    adapter = _wired(texts, tmp_path, dispatcher)
    async with asyncio.timeout(5):
        await asyncio.gather(*await boot(dispatcher, log))
        await adapter.start()
        await adapter.stop()  # only the poll below may read
        await adapter.poll_once()
        await adapter.drain()
    await adapter.stop()
    said = [m["content"] for m in await store.load(OWNER) if m["role"] == "user"]
    assert said == ["first", "second"]
    assert leftovers(tmp_path) == []


async def test_a_row_whose_step_hangs_does_not_hold_a_stop_past_its_limit(
    store: MessageStore,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    monkeypatch.setattr(stopping, "STOP_LIMIT", 0.05)
    texts = FakeStore(tmp_path / "chat.db")
    texts.add_message(OWNER, "stuck")
    (tmp_path / "cursor").write_text("0")
    stash = HeldLabel(tmp_path / "stash")
    dispatcher, _ = make_dispatcher(FakeProvider([]), store, InflightLog(tmp_path))
    adapter = _wired(texts, tmp_path, dispatcher, stash)
    await adapter.start()
    try:
        async with asyncio.timeout(5):
            await stash.reached.wait()
            await adapter.stop()
    finally:
        stash.release.set()  # its thread would hold up the loop's end
    assert leftovers(tmp_path) == []
    assert "cut off a text" in caplog.text


async def test_a_stop_waits_for_the_loop_and_the_row_together(
    store: MessageStore, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(stopping, "STOP_LIMIT", 0.5)
    monkeypatch.setattr(stopping, "in_database", lambda task: True)  # both hang there
    dispatcher, _ = make_dispatcher(FakeProvider([]), store, InflightLog(tmp_path))
    adapter = _wired(FakeStore(tmp_path / "chat.db"), tmp_path, dispatcher)
    hung = [asyncio.create_task(asyncio.sleep(60)) for _ in range(2)]
    adapter._tasks, adapter._in_hand = hung[:1], hung[1:]
    started = time.monotonic()
    await adapter.stop()
    assert time.monotonic() - started < 1.4  # one after the other takes 1.5
    for task in hung:
        task.cancel()


async def test_non_answer_still_runs_a_turn(tmp_path: Path) -> None:
    """When no card is pending the resolver returns False, so the message
    routes to its worker and runs a turn as normal."""
    harness = Harness(tmp_path)
    harness.resolve_approval = lambda message: False
    harness.store.add_message(OWNER, "just chatting", chat=OWNER)
    adapter = harness.adapter()
    await adapter.poll_once()
    await adapter.drain()
    assert [m.text for m in harness.delivered] == ["just chatting"]


async def test_poll_once_returns_without_awaiting_turn(tmp_path: Path) -> None:
    """poll_once enqueues and returns even when a turn never completes — the
    hung turn detaches onto its worker rather than stalling the poll loop."""
    harness = Harness(tmp_path)
    started = asyncio.Event()

    async def on_deliver(message: Message) -> None:
        started.set()
        await asyncio.Event().wait()  # never returns

    harness.on_deliver = on_deliver
    harness.store.add_message(OWNER, "hang", chat=OWNER)
    adapter = harness.adapter()
    await asyncio.wait_for(adapter.poll_once(), timeout=1.0)
    await asyncio.wait_for(started.wait(), timeout=1.0)
    await adapter.stop()  # cancels the hung worker


# --- dual-store reach: chief's own store plus the owner's (#286)


async def test_both_stores_are_polled(tmp_path: Path) -> None:
    """Chief keeps reading the owner's store so their existing monitors keep
    working — the documented reach of the new account boundary."""
    harness = Harness(tmp_path)
    harness.owner_store = FakeStore(tmp_path / "owner.db")
    harness.store.add_message(OWNER, "hi chief", chat=OWNER)
    harness.owner_store.add_message("+15559998888", "a friend texts the owner")
    adapter = harness.adapter()
    await adapter.poll_once()
    await adapter.drain()
    assert [m.text for m in harness.delivered] == [
        "hi chief",
        "a friend texts the owner",
    ]


async def test_chiefs_own_reply_in_the_owners_store_never_polls_back(
    tmp_path: Path,
) -> None:
    """The trap in dual-store reach: chief's reply lands in the OWNER's store
    as an ordinary is_from_me = 0 row from chief's handle. Polling it would
    have chief answer itself in a loop."""
    harness = Harness(tmp_path)
    harness.self_handles = (CHIEF,)
    harness.owner_store = FakeStore(tmp_path / "owner.db")
    harness.owner_store.add_message(CHIEF, "hello back", chat=CHIEF)
    harness.owner_store.add_message("+15559998888", "a friend texts the owner")
    adapter = harness.adapter()
    await adapter.poll_once()
    await adapter.drain()
    assert [m.text for m in harness.delivered] == ["a friend texts the owner"]


async def test_a_group_both_accounts_are_in_is_delivered_once(
    tmp_path: Path,
) -> None:
    """Adding chief to a family group is the natural thing to do with a chief
    that has its own contact card — and then every message in it exists in
    BOTH stores under different rowids, one guid. Delivering both copies costs
    two monitor runs and two classifier calls per message."""
    harness = Harness(tmp_path)
    harness.owner_store = FakeStore(tmp_path / "owner.db")
    date = chat_db_date(time.time() - 60)
    for store in (harness.store, harness.owner_store):
        store.add_message(
            "+15557776666", "dinner at 7", group=True, date=date, guid="g-dinner"
        )
    adapter = harness.adapter()
    await adapter.poll_once()
    await adapter.drain()
    assert [m.text for m in harness.delivered] == ["dinner at 7"]


async def test_a_group_delivers_once_whichever_store_sees_it_first(
    tmp_path: Path,
) -> None:
    """The two stores keep independent cursors and two Messages processes write
    them independently, so the owner's copy can land a tick ahead of chief's.
    Suppressing only on the chief-first order leaves the other order double-
    delivering; the guid key is the same in both copies whatever order they
    are read in."""
    harness = Harness(tmp_path)
    harness.owner_store = FakeStore(tmp_path / "owner.db")
    date = chat_db_date(time.time() - 60)
    harness.owner_store.add_message(
        "+15557776666", "dinner at 7", group=True, date=date, guid="g-dinner"
    )
    adapter = harness.adapter()
    await adapter.poll_once()  # owner's store gets there first
    await adapter.drain()
    harness.store.add_message(
        "+15557776666", "dinner at 7", group=True, date=date, guid="g-dinner"
    )
    await adapter.poll_once()
    await adapter.drain()
    assert [m.text for m in harness.delivered] == ["dinner at 7"]


async def test_a_catch_up_batch_from_both_stores_delivers_each_message_once(
    tmp_path: Path,
) -> None:
    """A restart or a backfill hands over each store's backlog in one go, so a
    message newer by far more than any time window sits between the two
    copies of the older one."""
    harness = Harness(tmp_path)
    harness.owner_store = FakeStore(tmp_path / "owner.db")
    sent = time.time() - 600
    for store in (harness.store, harness.owner_store):
        for n, when in ((1, sent), (2, sent + 10)):
            store.add_message(
                "+15557776666",
                f"m{n}",
                group=True,
                date=chat_db_date(when),
                guid=f"g-m{n}",
            )
    adapter = harness.adapter()
    await adapter.poll_once()
    await adapter.drain()
    assert [m.text for m in harness.delivered] == ["m1", "m2"]


def _dual(tmp_path: Path) -> tuple[Harness, FakeStore]:
    harness = Harness(tmp_path)
    harness.owner_store = owner = FakeStore(tmp_path / "owner.db")
    return harness, owner


def _group(store: FakeStore, text: str, guid: str, **kwargs: Any) -> None:
    date = chat_db_date(time.time() - 60)
    store.add_message("+15557776666", text, group=True, date=date, guid=guid, **kwargs)


async def _tick(adapter: IMessageAdapter) -> None:
    await adapter.poll_once()
    await adapter.drain()


async def _primed(harness: Harness) -> IMessageAdapter:
    """Boot an adapter (priming its cursors) and stop its loop at once, so only
    the test polls — the loop polling alongside would read rows twice."""
    adapter = harness.adapter()
    await adapter.start()
    await adapter.stop()
    return adapter


async def test_the_owners_copy_after_a_restart_is_not_delivered_again(
    tmp_path: Path,
) -> None:
    """In-memory state is gone after a restart, but chief's saved position is
    not, and chief's store still holds the message it already read."""
    harness, owner = _dual(tmp_path)
    first = await _primed(harness)
    _group(harness.store, "dinner at 7", "g-dinner")
    await _tick(first)
    restarted = await _primed(harness)
    _group(owner, "dinner at 7", "g-dinner")
    await _tick(restarted)
    assert [m.text for m in harness.delivered] == ["dinner at 7"]


async def test_a_copy_chief_has_not_read_yet_does_not_hide_the_other(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """After an outage chief's store has a backlog ahead of M while the owner's
    has M in its first batch. M sitting unread in chief's db is not M read."""
    monkeypatch.setattr(imessage_store, "POLL_BATCH_LIMIT", 1)
    harness, owner = _dual(tmp_path)
    _group(harness.store, "x", "g-x")
    _group(harness.store, "M", "g-m")
    _group(owner, "M", "g-m")
    adapter = harness.adapter()
    await _tick(adapter)
    await _tick(adapter)
    assert sorted(m.text for m in harness.delivered) == ["M", "x"]


async def test_the_mirror_backlog_in_the_owners_store_delivers_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(imessage_store, "POLL_BATCH_LIMIT", 1)
    harness, owner = _dual(tmp_path)
    _group(owner, "y", "g-y")
    _group(owner, "M", "g-m")
    _group(harness.store, "M", "g-m")
    adapter = harness.adapter()
    await _tick(adapter)
    await _tick(adapter)
    assert sorted(m.text for m in harness.delivered) == ["M", "y"]


async def test_the_chief_copy_after_a_restart_is_not_delivered_again(
    tmp_path: Path,
) -> None:
    """The owner's copy was read first; saved positions outlive the restart."""
    harness, owner = _dual(tmp_path)
    first = await _primed(harness)
    _group(owner, "M", "g-m")
    await _tick(first)
    restarted = await _primed(harness)
    _group(harness.store, "M", "g-m")
    await _tick(restarted)
    assert [m.text for m in harness.delivered] == ["M"]


async def test_the_owners_own_send_does_not_hide_chiefs_copy(
    tmp_path: Path,
) -> None:
    """The owner's send to a group is is_from_me = 1 in their store, which the
    poll never reads — even once the owner's position has passed it."""
    harness, owner = _dual(tmp_path)
    owner.add_message(OWNER, "on my way", from_me=1, group=True, guid="g-mine")
    _group(owner, "later", "g-later")
    adapter = harness.adapter()
    await _tick(adapter)
    harness.store.add_message(OWNER, "on my way", group=True, guid="g-mine")
    await _tick(adapter)
    assert "on my way" in [m.text for m in harness.delivered]


async def test_rows_below_where_the_owners_store_started_were_never_read(
    tmp_path: Path,
) -> None:
    """Enabling the owner's store starts it at its head, skipping its history.
    A backlog message in chief's store whose owner copy is in that history
    was never delivered from either side, so chief's copy must go through."""
    harness = Harness(tmp_path)
    _group(harness.store, "history", "g-history")
    await _primed(harness)  # chief alone, before the owner's store is set up
    harness.owner_store = owner = FakeStore(tmp_path / "owner.db")
    _group(harness.store, "M", "g-m")
    _group(owner, "M", "g-m")
    await _tick(await _primed(harness))
    assert [m.text for m in harness.delivered] == ["M"]


async def test_the_owners_saved_start_point_survives_a_restart(
    tmp_path: Path,
) -> None:
    """A history copy in the owner's store stays unread after a restart too:
    the start point is read back from disk, not taken as 0."""
    harness = Harness(tmp_path)
    _group(harness.store, "history", "g-history")
    await _primed(harness)  # chief alone, before the owner's store is set up
    harness.owner_store = owner = FakeStore(tmp_path / "owner.db")
    _group(owner, "M", "g-m")  # owner's history, below where its cursor starts
    await _primed(harness)  # the owner's first boot records that start point
    _group(harness.store, "M", "g-m")  # chief's copy, still unread
    await _tick(await _primed(harness))  # a restart reads the start point back
    assert [m.text for m in harness.delivered] == ["M"]


async def test_a_cursor_from_another_chat_db_starts_over_at_its_head(
    tmp_path: Path,
) -> None:
    """Moving data/ to chief's new account carries a cursor saved against the
    owner's chat.db. Trusted against chief's near-empty one, every shared copy
    in the owner's store reads as "already read by chief" while chief's own
    poll waits below a rowid its store never reaches: both copies lost."""
    harness, owner = _dual(tmp_path)
    harness.cursor_path.write_text("500")
    _group(harness.store, "old", "g-old")
    _group(owner, "old", "g-old")
    adapter = await _primed(harness)
    _group(harness.store, "N", "g-n")
    _group(owner, "N", "g-n")
    await _tick(adapter)
    assert [m.text for m in harness.delivered] == ["N"]


def _sent(epoch: float) -> int:
    """A ``message.date`` for a row sent at ``epoch`` (nanoseconds since 2001)."""
    return int((epoch - imessage_store.APPLE_EPOCH) * 1e9)


@pytest.mark.parametrize("saved", ["", "12x"], ids=["empty", "garbled"])
async def test_an_unreadable_cursor_resumes_from_messages_sent_after_its_write(
    tmp_path: Path, saved: str
) -> None:
    """A crash mid-write leaves the cursor empty, or garbled. Its mtime is the
    last write, so the rows sent after it are the ones still waiting."""
    harness = Harness(tmp_path)
    now = time.time()
    harness.store.add_message(OWNER, "handled", date=_sent(now - 900))
    harness.store.add_message(OWNER, "waiting", date=_sent(now - 100))
    harness.cursor_path.write_text(saved)
    written = now - 300
    os.utime(harness.cursor_path, (written, written))
    await _tick(await _primed(harness))
    assert [m.text for m in harness.delivered] == ["waiting"]
    # The resumed position is saved, so the next boot does not read it again.
    await _tick(await _primed(harness))
    assert [m.text for m in harness.delivered] == ["waiting"]


async def test_an_unreadable_cursor_never_skips_a_message_newer_than_its_write(
    tmp_path: Path,
) -> None:
    harness = Harness(tmp_path)
    now = time.time()
    harness.store.add_message(OWNER, "first", date=_sent(now - 50))
    harness.store.add_message(OWNER, "second", date=_sent(now - 10))
    harness.cursor_path.write_text("")
    written = now - 300
    os.utime(harness.cursor_path, (written, written))
    await _tick(await _primed(harness))
    assert [m.text for m in harness.delivered] == ["first", "second"]


async def test_a_missing_cursor_still_starts_at_the_newest_message(
    tmp_path: Path,
) -> None:
    harness = Harness(tmp_path)
    harness.store.add_message(OWNER, "old", date=_sent(time.time() - 900))
    await _tick(await _primed(harness))
    assert harness.delivered == []


async def test_a_failed_copy_lookup_delivers_rather_than_drops(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The cursor has already moved past the row, so an error here must not
    cost the message or the rest of the tick; a duplicate is the lesser harm."""

    def locked(*_: object) -> bool:
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(imessage, "has_guid", locked)
    harness, owner = _dual(tmp_path)
    _group(owner, "a", "g-a")
    _group(owner, "b", "g-b")
    await _tick(harness.adapter())
    assert [m.text for m in harness.delivered] == ["a", "b"]


async def test_a_genuine_repeat_in_a_shared_group_is_not_swallowed(
    tmp_path: Path,
) -> None:
    """The cost of keying cross-store dedup on the text instead: someone says
    "ok" twice in a group both accounts are in, and the second one is a real
    message. Distinct guids, so it survives."""
    harness = Harness(tmp_path)
    harness.owner_store = FakeStore(tmp_path / "owner.db")
    sent = time.time() - 60
    for n, when in ((1, sent), (2, sent + 2)):  # 2s apart
        for store in (harness.store, harness.owner_store):
            store.add_message(
                "+15557776666",
                "ok",
                group=True,
                date=chat_db_date(when),
                guid=f"g-ok-{n}",
            )
    adapter = harness.adapter()
    await adapter.poll_once()
    await adapter.drain()
    assert [m.text for m in harness.delivered] == ["ok", "ok"]


async def test_each_store_keeps_its_own_cursor(tmp_path: Path) -> None:
    """Rowids are per-store: one shared cursor would skip whichever store is
    behind, silently dropping messages."""
    harness = Harness(tmp_path)
    harness.owner_store = FakeStore(tmp_path / "owner.db")
    for i in range(5):
        harness.owner_store.add_message("+15559998888", f"owner-side {i}")
    harness.store.add_message(OWNER, "to chief", chat=OWNER)
    adapter = harness.adapter()
    await adapter.poll_once()
    await adapter.drain()
    assert len(harness.delivered) == 6
    # Across a restart both positions come back off disk. A shared cursor file
    # would carry the owner store's much higher rowid into chief's store and
    # swallow everything below it.
    harness.store.add_message(OWNER, "second", chat=OWNER)
    await _tick(await _primed(harness))
    assert [m.text for m in harness.delivered][-1:] == ["second"]


async def test_an_unreadable_owner_store_costs_that_store_not_the_daemon(
    tmp_path: Path,
) -> None:
    """Reading the owner's store needs a per-user Full Disk Access grant and a
    readable ~/Library/Messages. Missing either must not take `Daemon.start`
    down — the web UI is the other half of the boot check that would report
    it."""
    harness = Harness(tmp_path)
    harness.owner_store = FakeStore(tmp_path / "owner.db")
    harness.owner_store.path.write_bytes(b"not a database at all")
    adapter = harness.adapter()
    # start() then stop() before polling by hand: start() leaves the poll loop
    # running, and its first tick would race an explicit poll_once() over the
    # same rows (both fetch before either advances the cursor).
    await adapter.start()
    await adapter.stop()
    harness.store.add_message(OWNER, "hi chief", chat=OWNER)
    await adapter.poll_once()
    await adapter.drain()
    assert [m.text for m in harness.delivered] == ["hi chief"]


async def test_one_store_when_no_owner_store_is_configured(tmp_path: Path) -> None:
    harness = Harness(tmp_path)
    harness.store.add_message(OWNER, "hi", chat=OWNER)
    adapter = harness.adapter()
    await adapter.start()
    await adapter.stop()
    assert not (tmp_path / "cursor.owner").exists()


def test_open_ro_reads_refuses_writes_and_closes(tmp_path: Path) -> None:
    path = tmp_path / "chat.db"
    with sqlite3.connect(path) as conn:
        conn.execute("CREATE TABLE t (x INTEGER)")
    with open_ro(path) as ro:
        assert ro.execute("SELECT COUNT(*) FROM t").fetchone() == (0,)
        with pytest.raises(sqlite3.OperationalError):
            ro.execute("INSERT INTO t VALUES (1)")
    with pytest.raises(sqlite3.ProgrammingError):
        ro.execute("SELECT 1")


@pytest.mark.parametrize("associated", ["p:0/ABC-123", "bp:ABC-123", "ABC-123"])
def test_target_guid_strips_real_prefixes(associated: str) -> None:
    assert imessage_store.target_guid(associated) == "ABC-123"


def test_own_text_reads_only_chiefs_messages(tmp_path: Path) -> None:
    store = FakeStore(tmp_path / "chat.db")
    store.add_message(OWNER, "", from_me=1, body=SENT_BODY, guid="mine")
    store.add_message(OWNER, "theirs", guid="theirs")
    assert imessage_store.own_text(store.path, "mine") == "I’ll take the edi too"
    assert imessage_store.own_text(store.path, "theirs") is None
    assert imessage_store.own_text(store.path, "missing") is None


def test_read_up_to_is_the_send_time_of_chiefs_newest_read_text(tmp_path: Path) -> None:
    store = FakeStore(tmp_path / "chat.db")
    now = time.time()
    store.add_message(
        OWNER,
        "read",
        from_me=1,
        chat=OWNER,
        date=_sent(now - 300),
        date_read=_sent(now - 299),
    )
    store.add_message(
        OWNER,
        "read later",
        from_me=1,
        chat=OWNER,
        date=_sent(now - 200),
        date_read=_sent(now - 199),
    )
    store.add_message(OWNER, "unread", from_me=1, chat=OWNER, date=_sent(now - 100))
    mark = imessage_store.read_up_to(store.path, OWNER)
    assert mark == pytest.approx(now - 200, abs=1e-3)


def test_read_up_to_ignores_the_owners_own_texts(tmp_path: Path) -> None:
    store = FakeStore(tmp_path / "chat.db")
    now = time.time()
    store.add_message(
        OWNER, "theirs", chat=OWNER, date=_sent(now - 300), date_read=_sent(now - 299)
    )
    assert imessage_store.read_up_to(store.path, OWNER) is None


def test_read_up_to_ignores_a_group_chat_under_the_owners_handle(
    tmp_path: Path,
) -> None:
    store = FakeStore(tmp_path / "chat.db")
    now = time.time()
    with sqlite3.connect(store.path) as conn:  # a style-43 chat, not the 1:1 one
        conn.execute(
            "INSERT INTO chat (style, room_name, chat_identifier) VALUES (43, 'r', ?)",
            (OWNER,),
        )
    store.add_message(
        OWNER,
        "group",
        from_me=1,
        group=True,
        chat=OWNER,
        date=_sent(now - 200),
        date_read=_sent(now - 199),
    )
    assert imessage_store.read_up_to(store.path, OWNER) is None


def test_read_up_to_looks_only_at_the_newest_twenty_sends(tmp_path: Path) -> None:
    store = FakeStore(tmp_path / "chat.db")
    now = time.time()
    store.add_message(
        OWNER,
        "read long ago",
        from_me=1,
        chat=OWNER,
        date=_sent(now - 1000),
        date_read=_sent(now - 999),
    )
    for i in range(20):
        store.add_message(
            OWNER, f"unread {i}", from_me=1, chat=OWNER, date=_sent(now - 100 + i)
        )
    assert imessage_store.read_up_to(store.path, OWNER) is None


async def test_a_read_stamp_on_chiefs_text_moves_the_owners_mark(
    tmp_path: Path,
) -> None:
    harness = Harness(tmp_path)
    now = time.time()
    harness.store.add_message(
        OWNER,
        "reply",
        from_me=1,
        chat=OWNER,
        date=_sent(now - 60),
        date_read=_sent(now - 30),
    )
    await _tick(await _primed(harness))
    thread, at = harness.marks[-1]
    assert thread == OWNER
    assert at == pytest.approx(now - 60, abs=1e-3)


async def test_a_mark_is_sent_again_only_once_it_moves_or_failed(
    tmp_path: Path,
) -> None:
    """Each mark is a database write, and the poll runs every two seconds."""
    harness = Harness(tmp_path)
    now = time.time()
    adapter = await _primed(harness)
    harness.failing_marks = {OWNER}
    harness.store.add_message(
        OWNER,
        "reply",
        from_me=1,
        chat=OWNER,
        date=_sent(now - 60),
        date_read=_sent(now - 30),
    )
    await adapter.poll_once()
    assert harness.marks == []
    harness.failing_marks.clear()
    for _ in range(3):
        await _tick(adapter)
    assert len(harness.marks) == 1
    harness.store.add_message(OWNER, "thanks", date=_sent(now - 5))
    await _tick(adapter)
    assert len(harness.marks) == 2


async def test_nothing_from_before_a_held_text_went_out_marks_the_chat_read(
    tmp_path: Path,
) -> None:
    harness = Harness(tmp_path)
    harness.closed = True
    await harness.adapter().send(OWNER, "the backup failed")
    harness.closed = False
    adapter = await _primed(harness)
    harness.store.add_message(OWNER, "good morning", date=_sent(time.time()))
    await _tick(adapter)
    assert harness.marks == []  # the text is still waiting

    harness.store.add_message(OWNER, "you there?", date=_sent(time.time()))
    await adapter._send_held()
    await _tick(adapter)
    assert harness.marks == []  # written before the text went out

    read = time.time()
    harness.store.add_message(
        OWNER,
        "the backup failed",
        from_me=1,
        chat=OWNER,
        date=_sent(read),
        date_read=_sent(read),
    )
    await _tick(adapter)
    [(thread, at)] = harness.marks
    assert thread == OWNER
    assert at == pytest.approx(read, abs=1e-3)
    assert len(harness.delivered) == 2


async def test_a_text_held_for_one_owner_handle_leaves_the_others_mark_free(
    tmp_path: Path,
) -> None:
    other = "owner@example.com"
    harness = Harness(tmp_path)
    harness.owner_handles = (OWNER, other)
    harness.closed = True
    await harness.adapter().send(OWNER, "the backup failed")
    harness.closed = False
    adapter = await _primed(harness)
    harness.store.add_message(OWNER, "good morning")
    harness.store.add_message(other, "good morning")
    await _tick(adapter)
    assert [thread for thread, _ in harness.marks] == [other]


async def test_a_read_stamp_in_the_owners_copy_or_a_group_marks_nothing(
    tmp_path: Path,
) -> None:
    harness, owner = _dual(tmp_path)
    now = time.time()
    owner.add_message(
        OWNER,
        "reply",
        from_me=1,
        chat=OWNER,
        date=_sent(now - 60),
        date_read=_sent(now - 30),
    )
    harness.store.add_message(
        OWNER,
        "group reply",
        from_me=1,
        group=True,
        chat=OWNER,
        date=_sent(now - 60),
        date_read=_sent(now - 30),
    )
    await _tick(await _primed(harness))
    assert harness.marks == []


async def test_the_owners_one_to_one_text_marks_their_chat_read_when_sent(
    tmp_path: Path,
) -> None:
    harness = Harness(tmp_path)
    adapter = await _primed(harness)
    now = time.time()
    harness.store.add_message(OWNER, "hi chief", date=_sent(now - 5))
    await _tick(adapter)
    [(thread, at)] = harness.marks
    assert thread == OWNER
    assert at == pytest.approx(now - 5, abs=1e-3)


async def test_the_owners_text_after_a_read_stamp_moves_the_mark_to_the_text(
    tmp_path: Path,
) -> None:
    harness = Harness(tmp_path)
    adapter = await _primed(harness)
    now = time.time()
    harness.store.add_message(
        OWNER,
        "reply",
        from_me=1,
        chat=OWNER,
        date=_sent(now - 60),
        date_read=_sent(now - 30),
    )
    harness.store.add_message(OWNER, "thanks", date=_sent(now - 5))
    await _tick(adapter)
    thread, at = harness.marks[-1]
    assert thread == OWNER
    assert at == pytest.approx(now - 5, abs=1e-3)


async def test_only_the_owners_one_to_one_text_marks_their_chat(tmp_path: Path) -> None:
    harness, owner = _dual(tmp_path)
    adapter = await _primed(harness)
    now = time.time()
    harness.store.add_message(
        OWNER, "in a group", group=True, chat="chat-1", date=_sent(now - 5)
    )
    harness.store.add_message("+15557776666", "a stranger")
    harness.store.add_message(OWNER, "loved a message", tapback=2000)
    owner.add_message(OWNER, "from the owner's copy")
    await _tick(adapter)
    assert harness.marks == []


@pytest.mark.parametrize("failing", [0, 1])
async def test_a_failed_read_mark_is_kept_and_holds_up_nothing(
    tmp_path: Path, failing: int, caplog: pytest.LogCaptureFixture
) -> None:
    handles = (OWNER, "owner@example.com")
    harness = Harness(tmp_path)
    harness.owner_handles = handles
    harness.failing_marks = {handles[failing]}
    adapter = await _primed(harness)
    now = time.time()
    for handle in handles:
        harness.store.add_message(handle, "hi chief", date=_sent(now - 5))
    await _tick(adapter)
    assert [m.text for m in harness.delivered] == ["hi chief", "hi chief"]
    assert [thread for thread, _ in harness.marks] == [handles[1 - failing]]
    assert "read mark failed" in caplog.text

    harness.failing_marks.clear()
    await _tick(adapter)  # the text is behind the cursor by now
    thread, at = harness.marks[-1]
    assert thread == handles[failing]
    assert at == pytest.approx(now - 5, abs=1e-3)


async def test_the_owners_text_marks_their_chat_when_their_own_store_is_unreadable(
    tmp_path: Path,
) -> None:
    harness, owner = _dual(tmp_path)
    adapter = await _primed(harness)
    harness.store.add_message(OWNER, "hi chief", date=_sent(time.time() - 5))
    with sqlite3.connect(owner.path) as conn:
        conn.execute("DROP TABLE message")
    with pytest.raises(sqlite3.Error):
        await adapter.poll_once()
    await adapter.drain()
    assert [m.text for m in harness.delivered] == ["hi chief"]
    assert [thread for thread, _ in harness.marks] == [OWNER]


QUESTION = "approve tool call gray({})? (#1)"


class CardHarness(Harness):
    """An adapter answering a real broker through the real
    dispatcher, with one card open and chief's sent copy of it in chat.db."""

    def __init__(self, tmp_path: Path, messages: MessageStore) -> None:
        super().__init__(tmp_path)
        self.approvals = ApprovalBroker()
        dispatcher = Dispatcher(
            make_manager(FakeProvider([]), messages), approvals=self.approvals
        )
        self.resolve_approval = dispatcher.resolve_approval
        self.store.add_message(OWNER, QUESTION, from_me=1, chat=OWNER, guid="C1")

    async def card(self) -> Card:
        async def send(card: Card) -> None:
            pass

        return await self.approvals.park(OWNER, lambda _n: QUESTION, send)

    async def poll(self) -> None:
        adapter = self.adapter()
        await adapter.poll_once()
        await adapter.drain()
        await adapter.stop()


@pytest.mark.parametrize(
    ("kind", "target", "verdict"),
    [
        (2001, "p:0/C1", Approval.ONCE),
        (2000, "bp:C1", Approval.HERE),
        (2002, "p:0/C1", Approval.DENY),
    ],
)
async def test_tapbacks_resolve_the_card(
    tmp_path: Path, store: MessageStore, kind: int, target: str, verdict: Approval
) -> None:
    harness = CardHarness(tmp_path, store)
    card = await harness.card()
    harness.store.add_message(
        OWNER, "Reacted to a message", tapback=kind, target=target, chat=OWNER
    )
    await harness.poll()
    assert await asyncio.wait_for(card.future, 1) == Answer(verdict)
    assert harness.delivered == []


async def test_tapback_on_a_non_card_or_from_a_stranger_does_nothing(
    tmp_path: Path, store: MessageStore
) -> None:
    harness = CardHarness(tmp_path, store)
    card = await harness.card()
    harness.store.add_message(OWNER, "hello", from_me=1, chat=OWNER, guid="C2")
    for target in ("p:0/C2", "p:0/NOPE"):
        harness.store.add_message(OWNER, "x", tapback=2001, target=target)
    harness.store.add_message("+15559998888", "x", tapback=2001, target="p:0/C1")
    harness.store.add_message(OWNER, "x", tapback=2003, target="p:0/C1")  # laugh
    harness.store.add_message(OWNER, "x", tapback=3001, target="p:0/C1")  # removal
    await harness.poll()
    assert harness.approvals.pending(OWNER) == [card]
    assert harness.delivered == []


async def test_threaded_reply_text_denies_with_reason(
    tmp_path: Path, store: MessageStore
) -> None:
    harness = CardHarness(tmp_path, store)
    card = await harness.card()
    harness.store.add_message(OWNER, "not today", origin="C1", chat=OWNER)
    await harness.poll()
    assert await asyncio.wait_for(card.future, 1) == Answer(Approval.DENY, "not today")
    assert harness.delivered == []


@pytest.mark.parametrize(
    ("text", "verdict"),
    [("yes", Approval.ONCE), ("always", Approval.HERE), ("yes 1", Approval.ONCE)],
)
async def test_threaded_reply_yes_and_always_approve(
    tmp_path: Path, store: MessageStore, text: str, verdict: Approval
) -> None:
    harness = CardHarness(tmp_path, store)
    card = await harness.card()
    harness.store.add_message(OWNER, text, origin="C1", chat=OWNER)
    await harness.poll()
    assert await asyncio.wait_for(card.future, 1) == Answer(verdict)
    assert harness.delivered == []


@pytest.mark.parametrize(
    ("text", "verdict"), [("yes 1", Approval.ONCE), ("no 1", Approval.DENY)]
)
async def test_numbered_fallback_resolves_card_n(
    tmp_path: Path, store: MessageStore, text: str, verdict: Approval
) -> None:
    harness = CardHarness(tmp_path, store)
    card = await harness.card()
    harness.store.add_message(OWNER, text, chat=OWNER)
    await harness.poll()
    assert await asyncio.wait_for(card.future, 1) == Answer(verdict)
    assert harness.delivered == []


async def test_ordinary_owner_message_never_resolves_a_pending_card(
    tmp_path: Path, store: MessageStore
) -> None:
    harness = CardHarness(tmp_path, store)
    card = await harness.card()
    harness.store.add_message(OWNER, "yes", chat=OWNER)
    await harness.poll()
    assert [m.text for m in harness.delivered] == ["yes"]
    assert harness.approvals.pending(OWNER) == [card]


def test_group_chats_gives_a_named_groups_name_and_people(tmp_path: Path) -> None:
    store = FakeStore(tmp_path / "chat.db")
    store.add_group("chat111", "Family", [OWNER, "+15552223333"])
    assert group_chats(store.path, ["chat111"]) == {
        "chat111": GroupChat("Family", (OWNER, "+15552223333"))
    }


def test_an_unnamed_group_has_no_name_and_skips_missing_people(
    tmp_path: Path,
) -> None:
    store = FakeStore(tmp_path / "chat.db")
    store.add_group("chat222", None, ["+15552223333"])
    store.add_group("chat333", "", [])
    assert group_chats(store.path, ["chat222", "chat333"]) == {
        "chat222": GroupChat("", ("+15552223333",)),
        "chat333": GroupChat("", ()),
    }


def test_one_identifier_with_a_row_per_service_merges_name_and_people(
    tmp_path: Path,
) -> None:
    store = FakeStore(tmp_path / "chat.db")
    store.add_group("chat444", None, ["+15552223333", OWNER])
    store.add_group("chat444", "Crew", [OWNER, "+15554445555"])
    found = group_chats(store.path, ["chat444"])
    assert found == {
        "chat444": GroupChat("Crew", (OWNER, "+15554445555", "+15552223333"))
    }


def test_a_one_to_one_chat_and_no_identifiers_are_not_groups(tmp_path: Path) -> None:
    store = FakeStore(tmp_path / "chat.db")
    store.add_message(OWNER, "hi", chat=OWNER)
    assert group_chats(store.path, [OWNER]) == {}
    assert group_chats(store.path, []) == {}


def test_a_name_with_bad_bytes_does_not_lose_the_other_groups(tmp_path: Path) -> None:
    store = FakeStore(tmp_path / "chat.db")
    store.add_group("chat555", "Family", [OWNER])
    store.add_group("chat666", "Crew", [OWNER])
    with sqlite3.connect(store.path) as conn:
        conn.execute(
            "UPDATE chat SET display_name = CAST(x'4372ff77' AS TEXT) "
            "WHERE chat_identifier = 'chat666'"
        )
    assert group_chats(store.path, ["chat555", "chat666"]) == {
        "chat555": GroupChat("Family", (OWNER,)),
        "chat666": GroupChat("Cr\ufffdw", (OWNER,)),
    }
