"""Quiet notices: a squad member that goes quiet tells its leader once (#475)."""

import asyncio
import time
from collections.abc import Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, cast

import pytest
from sqlalchemy.ext.asyncio import AsyncEngine

from chief.adapters.base import OWNER, PEER, SYSTEM, Message
from chief.agent.activity import Activity, read_activity
from chief.agent.manager import SessionManager
from chief.approvals import Card
from chief.peers.envelope import PeerMessage, mail_row, new_id
from chief.peers.router import PeerRouter
from chief.persistence.db import make_session_factory
from chief.persistence.models import PeerMessageRow
from chief.persistence.squads import SquadStore
from chief.persistence.store import MessageStore
from chief.provider.base import SENDER_KEY
from chief.provider.images import MAIL_ID_KEY
from chief.squads.notices import QUIET_CUTOFF_SECONDS, QuietNotices
from tests.fakes import FakeProvider, text_turn, tool_turn
from tests.peers.test_peers import Ticks
from tests.squads.test_board import LEAD, A
from tests.squads.test_service import manager
from tests.squads.test_squad_cards import carding, cards, member_wakes, web_squad

__all__ = ["manager"]

MIN = 60
QUIET = 10 * MIN
PROXY = "web:proxy"


@dataclass
class FakeSession:
    """A member's live session, as its quiet check reads it."""

    running: bool = False  # a turn is in progress
    waiting: bool = False  # a turn holds the member but has not begun
    current_tool: str | None = None
    seen: float | None = None
    worked: float | None = None
    typed: bool = False
    outcome_queued: bool = False
    stamped: bool = True  # a turn of its own has stamped it: its reads are live
    # Answers for the next reads, in order; after them, the fields above.
    reads: list[Activity] = field(default_factory=list)

    @property
    def busy(self) -> bool:
        return self.running or self.waiting

    async def activity(self) -> Activity:
        if self.reads:
            return self.reads.pop(0)
        return Activity(
            seen=self.seen,
            worked=self.worked,
            typed=self.typed,
            running=self.running,
            tool=self.current_tool,
        )


class Outbox:
    """Saves each notice as the router does, in place of waking the leader."""

    def __init__(self, store: MessageStore) -> None:
        self.store = store
        self.sent: list[PeerMessage] = []
        self.announced: list[tuple[str, str, list[str]]] = []
        self.outside: set[str] = set()  # the sessions whose chat has others in it

    async def deliver(
        self, message: PeerMessage, channel: str, rendered: str, label: str
    ) -> None:
        self.sent.append(message)
        await self.store.save_mail(mail_row(message, rendered, label))

    async def label(self, sender: str, to: str) -> str:
        """The label a session's words get: an outsider may be behind some."""
        return SYSTEM if sender in self.outside else PEER

    async def announce(self, sender: str, post_id: str, to: Sequence[str]) -> list[str]:
        """Record a wake for a row the caller has already saved."""
        self.announced.append((sender, post_id, list(to)))
        return []


@dataclass
class Scene:
    now: float
    session: FakeSession
    leader: FakeSession
    cards: list[Card]
    subagents: set[str]
    outbox: Outbox
    notices: QuietNotices
    clock: list[float]
    store: MessageStore

    async def tick(self, *, after: float = 0.0) -> None:
        """Run one quiet check, ``after`` seconds past the scene's start."""
        self.clock[0] = self.now + after
        await self.notices.tick()

    async def mail(self, sender: str, recipient: str, at: float) -> None:
        """Save a delivered message, as if it arrived at ``at``."""
        await self.store.save_mail(
            PeerMessageRow(
                id=new_id(),
                sender=sender,
                recipient=recipient,
                text="hi",
                sender_label="peer",
                created_at=at,
                delivered_at=at,
            )
        )


@pytest.fixture
async def squad_store(engine: AsyncEngine) -> SquadStore:
    squads = SquadStore(make_session_factory(engine))
    squad = await squads.insert("site", LEAD, made=True)
    await squads.add_member(squad.id, A, made=True)
    return squads


@pytest.fixture
def scene(
    squad_store: SquadStore,
    store: MessageStore,
    manager: SessionManager,
    monkeypatch: pytest.MonkeyPatch,
) -> Scene:
    # Whole seconds: a stored time keeps microseconds, and these are compared.
    now = float(int(time.time()))
    session = FakeSession()
    leader = FakeSession()
    sessions = {A: session, LEAD: leader}
    cards: list[Card] = []
    subagents: set[str] = set()
    outbox = Outbox(store)
    clock = [now]
    monkeypatch.setattr(manager, "peek", sessions.get)
    notices = QuietNotices(
        squad_store,
        store,
        cast(PeerRouter, outbox),
        manager,
        lambda key: [card for card in cards if card.thread_key == key],
        lambda key: key in subagents,
        QUIET,
        clock=lambda: clock[0],
    )
    return Scene(now, session, leader, cards, subagents, outbox, notices, clock, store)


def _card(thread: str, card_id: int, *, told: bool = False, held: bool = False) -> Card:
    card = Card(card_id, thread, "run it?", asyncio.get_running_loop().create_future())
    card.notice = "rm -rf" if held else ""
    card.told_leader = LEAD if told else None
    return card


def _mail_opener(sender: str) -> dict[str, Any]:
    """A turn a member opens on mail another session sent it."""
    return {"role": "user", "content": "go", SENDER_KEY: sender, MAIL_ID_KEY: "m"}


def _calls(name: str) -> dict[str, Any]:
    """An assistant message asking for one tool call, then its result follows."""
    call = {
        "id": "c",
        "type": "function",
        "function": {"name": name, "arguments": "{}"},
    }
    return {"role": "assistant", "content": "", "tool_calls": [call]}


TOOL_RESULT = {"role": "tool", "tool_call_id": "c", "content": "ok"}
CLOSING = {"role": "assistant", "content": "done"}


async def test_a_member_quiet_in_a_tool_call_gets_one_notice_naming_it(
    scene: Scene,
) -> None:
    scene.session.running = True
    scene.session.current_tool = "shell"
    scene.session.seen = scene.session.worked = scene.now - 11 * MIN
    await scene.tick()
    [sent] = scene.outbox.sent
    assert (sent.sender, sent.to) == (f"{A} (quiet)", LEAD)
    assert "has been quiet for 11 minutes: running shell." in sent.text
    await scene.tick()  # the notice is the leader's latest word: no repeat
    assert len(scene.outbox.sent) == 1


async def test_a_member_quiet_while_the_model_thinks_names_the_model(
    scene: Scene,
) -> None:
    scene.session.running = True
    scene.session.seen = scene.session.worked = scene.now - 11 * MIN
    await scene.tick()
    [sent] = scene.outbox.sent
    assert "has been quiet for 11 minutes: waiting on the model." in sent.text


async def test_a_member_still_producing_output_gets_no_notice(scene: Scene) -> None:
    scene.session.running = True
    scene.session.current_tool = "shell"
    scene.session.seen = scene.session.worked = scene.now - 1 * MIN
    await scene.tick()
    assert scene.outbox.sent == []


async def test_a_member_that_told_its_leader_and_then_hangs_gets_one_notice(
    scene: Scene,
) -> None:
    # "Starting now" is its last output; the leader hearing it is not a report.
    scene.session.running = True
    scene.session.seen = scene.session.worked = scene.now - 11 * MIN
    await scene.mail(A, LEAD, scene.now - 11 * MIN)
    await scene.tick()
    [sent] = scene.outbox.sent
    assert "has been quiet for 11 minutes: waiting on the model." in sent.text
    await scene.tick()
    assert len(scene.outbox.sent) == 1


async def test_a_member_that_acts_again_and_goes_quiet_is_reported_again(
    scene: Scene,
) -> None:
    scene.session.running = True
    scene.session.current_tool = "shell"
    scene.session.seen = scene.session.worked = scene.now - 11 * MIN
    await scene.tick()
    # It output and worked again after the notice.
    scene.session.seen = scene.session.worked = scene.now + 1 * MIN
    await scene.tick(after=12 * MIN)
    assert len(scene.outbox.sent) == 2


async def test_a_member_that_streams_output_after_a_notice_is_reported_again(
    scene: Scene,
) -> None:
    scene.session.running = True
    scene.session.current_tool = "shell"
    scene.session.seen = scene.session.worked = scene.now - 11 * MIN
    await scene.tick()
    # Output without a tool moves its last output, not its work: quiet again.
    scene.session.seen = scene.now + 1 * MIN
    await scene.tick(after=12 * MIN)
    assert len(scene.outbox.sent) == 2


async def test_a_stopped_squad_gets_no_notice(
    scene: Scene, monkeypatch: pytest.MonkeyPatch, manager: SessionManager
) -> None:
    async def stopped(thread: str) -> bool:
        return True

    monkeypatch.setattr(manager, "stopped", stopped)
    scene.session.running = True
    scene.session.current_tool = "shell"
    scene.session.seen = scene.session.worked = scene.now - 11 * MIN
    await scene.tick()
    assert scene.outbox.sent == []


async def test_a_member_stopped_after_work_with_no_word_gets_one_notice(
    scene: Scene,
) -> None:
    scene.session.worked = scene.now - 11 * MIN
    scene.session.seen = scene.now - 11 * MIN
    await scene.tick()
    [sent] = scene.outbox.sent
    assert "stopped without a word after its last work." in sent.text


async def test_reports_then_a_closing_line_gets_no_notice(scene: Scene) -> None:
    scene.session.worked = scene.now - 13 * MIN  # the turn began here
    await scene.mail(A, LEAD, scene.now - 12 * MIN)  # the report, in the turn
    scene.session.seen = scene.now - 11 * MIN  # the closing line; no tool ran
    await scene.tick()
    assert scene.outbox.sent == []


async def test_reports_then_more_commands_and_a_stop_gets_one_notice(
    scene: Scene,
) -> None:
    await scene.mail(A, LEAD, scene.now - 12 * MIN)
    scene.session.worked = scene.now - 11 * MIN
    scene.session.seen = scene.now - 11 * MIN
    await scene.tick()
    assert len(scene.outbox.sent) == 1


async def test_an_action_older_than_the_cutoff_is_ignored(scene: Scene) -> None:
    old = scene.now - QUIET_CUTOFF_SECONDS - MIN
    scene.session.running = True
    scene.session.current_tool = "shell"
    scene.session.seen = old
    scene.session.worked = old
    await scene.tick()
    assert scene.outbox.sent == []


async def test_a_turn_opened_by_the_owners_typed_text_gets_no_notice(
    scene: Scene,
) -> None:
    scene.session.running = True
    scene.session.current_tool = "shell"
    scene.session.seen = scene.session.worked = scene.now - 11 * MIN
    scene.session.typed = True
    await scene.tick()
    assert scene.outbox.sent == []


async def test_an_owners_running_turn_is_reported_when_its_member_owes_a_report(
    scene: Scene,
) -> None:
    await scene.mail(LEAD, A, scene.now + 1)
    scene.session.running = True
    scene.session.current_tool = "shell"
    scene.session.seen = scene.session.worked = scene.now - 11 * MIN
    scene.session.typed = True
    await scene.tick()
    [sent] = scene.outbox.sent
    assert "running shell" in sent.text


async def test_an_owners_turn_that_stopped_is_not_reported_even_if_owed(
    scene: Scene,
) -> None:
    await scene.mail(LEAD, A, scene.now + 1)
    scene.session.seen = scene.session.worked = scene.now - 11 * MIN
    scene.session.typed = True
    await scene.tick()
    assert scene.outbox.sent == []


async def test_a_held_call_the_leader_was_told_of_is_not_repeated(
    scene: Scene,
) -> None:
    scene.cards.append(_card(A, 1, told=True, held=True))
    scene.session.running = True
    scene.session.current_tool = "shell"
    scene.session.seen = scene.session.worked = scene.now - 11 * MIN
    await scene.tick()
    assert scene.outbox.sent == []


async def test_an_approval_the_leader_was_told_of_is_not_repeated(
    scene: Scene,
) -> None:
    scene.cards.append(_card(A, 1, told=True))
    scene.session.running = True
    scene.session.current_tool = "shell"
    scene.session.seen = scene.session.worked = scene.now - 11 * MIN
    await scene.tick()
    assert scene.outbox.sent == []


async def test_a_card_told_of_an_earlier_leader_does_not_silence_the_new_one(
    scene: Scene,
) -> None:
    card = _card(A, 1)
    card.told_leader = "web:old-lead"
    scene.cards.append(card)
    scene.session.running = True
    scene.session.current_tool = "shell"
    scene.session.seen = scene.session.worked = scene.now - 11 * MIN
    await scene.tick()
    [sent] = scene.outbox.sent
    assert "running shell; waiting for approval #1." in sent.text


async def test_an_approval_the_leader_was_not_told_of_is_named(scene: Scene) -> None:
    scene.cards.append(_card(A, 1))
    scene.session.running = True
    scene.session.current_tool = "shell"
    scene.session.seen = scene.session.worked = scene.now - 11 * MIN
    await scene.tick()
    [sent] = scene.outbox.sent
    assert "running shell; waiting for approval #1." in sent.text


async def test_running_subagents_are_named_in_the_notice(scene: Scene) -> None:
    scene.subagents.add(A)
    scene.session.running = True
    scene.session.current_tool = "shell"
    scene.session.seen = scene.session.worked = scene.now - 11 * MIN
    await scene.tick()
    [sent] = scene.outbox.sent
    assert "running shell; subagents still running." in sent.text


async def test_a_turn_still_waiting_for_a_free_slot_gets_no_notice(
    scene: Scene,
) -> None:
    # Its stamps are from the member's previous turn, long past.
    scene.session.waiting = True
    scene.session.seen = scene.session.worked = scene.now - 11 * MIN
    await scene.tick()
    assert scene.outbox.sent == []


async def test_an_output_seen_just_before_sending_cancels_the_notice(
    scene: Scene,
) -> None:
    quiet = Activity(scene.now - 11 * MIN, scene.now - 11 * MIN, running=True)
    scene.session.reads = [
        quiet,  # the check
        Activity(scene.now, scene.now - 11 * MIN, running=True),  # it output again
    ]
    await scene.tick()
    assert scene.outbox.sent == []


async def test_a_stopped_chat_with_others_is_reported_only_when_it_owes_its_leader(
    scene: Scene,
) -> None:
    # An outsider's own talk with the member is work, but not the leader's.
    scene.outbox.outside.add(A)
    scene.session.seen = scene.session.worked = scene.now - 11 * MIN
    await scene.tick()
    assert scene.outbox.sent == []

    # The leader's task was read after the member joined the squad.
    await scene.mail(LEAD, A, time.time())
    await scene.tick()
    [sent] = scene.outbox.sent
    assert "stopped without a word" in sent.text


async def test_a_running_chat_with_others_that_hangs_is_reported(scene: Scene) -> None:
    scene.outbox.outside.add(A)
    scene.session.running = True
    scene.session.seen = scene.session.worked = scene.now - 11 * MIN
    await scene.tick()
    assert len(scene.outbox.sent) == 1


async def test_a_quiet_notice_leaves_the_stop_notice_owed(scene: Scene) -> None:
    # The leader's task was read after the member joined the squad.
    await scene.mail(LEAD, A, time.time())
    scene.session.running = True
    scene.session.current_tool = "shell"
    scene.session.seen = scene.session.worked = scene.now - 11 * MIN
    await scene.tick()
    [sent] = scene.outbox.sent
    assert sent.sender == f"{A} (quiet)"
    assert await scene.store.owes_report(A, LEAD, A)


async def test_heard_from_matches_the_member_and_its_notices_exactly(
    scene: Scene,
) -> None:
    assert await scene.store.heard_from(A, LEAD) is None
    await scene.mail("web:aXb (quiet)", LEAD, scene.now)
    assert await scene.store.heard_from(A, LEAD) is None
    await scene.mail("web:a_b (quiet)", LEAD, scene.now)
    assert await scene.store.heard_from("web:a_b", LEAD) == scene.now
    assert await scene.store.heard_from(A, LEAD) is None
    await scene.mail(f"{A} (quiet)", "web:other", scene.now + 1)
    assert await scene.store.heard_from(A, "web:other") == scene.now + 1
    await scene.mail(A, LEAD, scene.now + 2)
    assert await scene.store.heard_from(A, LEAD) == scene.now + 2


async def test_a_held_call_notice_is_chiefs_report_not_the_member_hearing_from_it(
    scene: Scene,
) -> None:
    # The gate reports a stranger member's held call to its leader; that is not the
    # member speaking, so a quiet notice for the member still is due.
    await scene.mail(f"{A} (gated call #1)", LEAD, scene.now)
    assert await scene.store.heard_from(A, LEAD) is None
    # The member's own stop notice over a held call is it speaking.
    await scene.mail(f"{A} (held call #1)", LEAD, scene.now)
    assert await scene.store.heard_from(A, LEAD) == scene.now


async def test_a_held_call_notice_leaves_the_stop_notice_over_that_call_owed(
    scene: Scene,
) -> None:
    read = time.time()  # after the member joined the squad
    await scene.mail(LEAD, A, read)
    await scene.mail(f"{A} (gated call #1)", LEAD, read + 1)
    assert await scene.store.owes_report(A, LEAD, f"{A} (held call #1)")


async def test_the_owners_typed_turn_is_stamped_and_is_not_work(
    tmp_path: Path, sock_path: Path
) -> None:
    provider = FakeProvider([])
    provider.route("OWNER-TYPED", [text_turn("ok")])
    async with web_squad(tmp_path, sock_path, provider) as (app, _client):
        ticks = Ticks(app)
        session = await app.dispatcher._manager.get_or_create(A, "web")
        await app.dispatcher.handle(Message("web", OWNER, A, "OWNER-TYPED"))
        await ticks.wait(A)
        activity = await session.activity()
        assert activity.seen is not None and activity.worked is not None
        assert activity.typed


async def test_a_turn_with_a_tool_call_is_stamped_as_work(
    tmp_path: Path, sock_path: Path
) -> None:
    provider = FakeProvider([])
    provider.route(
        "LEAD-GO", [tool_turn("squad", {"action": "members"}), text_turn("ok")]
    )
    async with web_squad(tmp_path, sock_path, provider) as (app, _client):
        ticks = Ticks(app)
        session = await app.dispatcher._manager.get_or_create(A, "web")
        await app.dispatcher.handle(Message("web", SYSTEM, A, "LEAD-GO"))
        await ticks.wait(A)
        activity = await session.activity()
        assert activity.worked is not None and not activity.typed


async def test_a_real_card_from_the_gate_is_asked_not_held_and_untold(
    tmp_path: Path, sock_path: Path
) -> None:
    # With a leader present the card is shown in the leader's chat, not held,
    # and the leader is not told of it: a quiet member waiting on it is named.
    async with web_squad(tmp_path, sock_path, carding()) as (app, _client):
        await member_wakes(app)
        [card] = cards(app)
        assert not card.held and card.told_leader is None
        assert card.shown_in == LEAD


# After a restart no session is loaded: the transcript is all there is to read.


@pytest.fixture
def restarted(
    scene: Scene, manager: SessionManager, monkeypatch: pytest.MonkeyPatch
) -> Scene:
    monkeypatch.setattr(manager, "peek", lambda thread: None)
    return scene


async def test_after_a_restart_a_quiet_member_is_reported_once(
    restarted: Scene,
) -> None:
    await restarted.store.append(A, [_mail_opener(LEAD), _calls("shell"), TOOL_RESULT])
    await restarted.tick(after=11 * MIN)
    [sent] = restarted.outbox.sent
    assert "stopped without a word after its last work." in sent.text
    await restarted.tick(after=12 * MIN)
    assert len(restarted.outbox.sent) == 1


async def test_after_a_restart_reports_then_a_closing_line_get_no_notice(
    restarted: Scene,
) -> None:
    await restarted.store.append(
        A, [_mail_opener(LEAD), _calls("send_msg"), TOOL_RESULT, CLOSING]
    )
    await restarted.mail(A, LEAD, time.time())
    await restarted.tick(after=11 * MIN)
    assert restarted.outbox.sent == []


async def test_after_a_restart_a_turn_the_owner_typed_gets_no_notice(
    restarted: Scene,
) -> None:
    opener = {"role": "user", "content": "hi", SENDER_KEY: OWNER}
    await restarted.store.append(A, [opener, _calls("shell"), TOOL_RESULT])
    await restarted.tick(after=11 * MIN)
    assert restarted.outbox.sent == []


async def test_after_a_restart_a_member_woken_by_mail_that_only_talks_is_reported(
    restarted: Scene,
) -> None:
    await restarted.store.append(A, [_mail_opener(LEAD), CLOSING])
    await restarted.tick(after=11 * MIN)
    [sent] = restarted.outbox.sent
    assert "stopped without a word after its last work." in sent.text


async def test_after_a_restart_a_quiet_tool_call_is_reported_from_the_transcript(
    restarted: Scene,
) -> None:
    await restarted.store.append(A, [_mail_opener(LEAD), _calls("shell"), TOOL_RESULT])
    await restarted.tick(after=11 * MIN)
    assert len(restarted.outbox.sent) == 1


async def test_a_transcript_is_read_again_only_when_it_has_grown(
    restarted: Scene, monkeypatch: pytest.MonkeyPatch
) -> None:
    reads: list[str] = []

    async def counting(store: MessageStore, thread: str) -> Activity:
        reads.append(thread)
        return await read_activity(store, thread)

    monkeypatch.setattr("chief.squads.notices.read_activity", counting)
    await restarted.store.append(A, [_mail_opener(LEAD), _calls("shell"), TOOL_RESULT])
    await restarted.tick(after=11 * MIN)
    await restarted.tick(after=12 * MIN)
    assert reads == [A]
    await restarted.store.append(A, [_calls("shell"), TOOL_RESULT])
    await restarted.tick(after=13 * MIN)
    assert reads == [A, A]


@dataclass
class Unstamped:
    """A loaded session that no turn of its own has stamped, as after ``/model``."""

    stamped: bool = False
    busy: bool = False
    outcome_queued: bool = False

    async def activity(self) -> Activity:
        raise AssertionError("an unstamped session is read through the transcript")


async def test_a_loaded_unstamped_session_reads_its_transcript_once_not_every_tick(
    restarted: Scene, manager: SessionManager, monkeypatch: pytest.MonkeyPatch
) -> None:
    reads: list[str] = []

    async def counting(store: MessageStore, thread: str) -> Activity:
        reads.append(thread)
        return await read_activity(store, thread)

    monkeypatch.setattr("chief.squads.notices.read_activity", counting)
    monkeypatch.setattr(
        manager, "peek", lambda thread: Unstamped() if thread == A else None
    )
    await restarted.store.append(A, [_mail_opener(LEAD), _calls("shell"), TOOL_RESULT])
    await restarted.tick(after=11 * MIN)
    await restarted.tick(after=12 * MIN)
    assert reads == [A]
    assert len(restarted.outbox.sent) == 1
    await restarted.tick(after=25 * 60 * MIN)
    assert reads == [A]


async def test_a_member_that_left_its_squad_is_dropped_from_the_quiet_check(
    restarted: Scene, squad_store: SquadStore
) -> None:
    await restarted.store.append(A, [_mail_opener(LEAD), _calls("shell"), TOOL_RESULT])
    await restarted.tick(after=11 * MIN)
    await squad_store.remove(A)
    await restarted.tick(after=12 * MIN)
    assert A not in restarted.notices._transcripts
    assert A not in restarted.notices._told


async def _proxied_leader(
    scene: Scene, squad_store: SquadStore, store: MessageStore
) -> None:
    """A leader with a proxy, quiet for longer than the limit, after its work."""
    await store.ensure_session(PROXY, "web")
    await squad_store.set_proxy(LEAD, PROXY)
    scene.leader.seen = scene.leader.worked = scene.now - 11 * MIN


async def test_a_stopped_leader_is_quiet_only_once_its_members_are_idle(
    scene: Scene, squad_store: SquadStore, store: MessageStore
) -> None:
    await _proxied_leader(scene, squad_store, store)
    scene.session.running = True
    scene.session.seen = scene.now - MIN
    await scene.tick()
    assert scene.outbox.sent == []  # its member is at work: the leader waits on it
    scene.session.running = False
    await scene.tick()
    [sent] = scene.outbox.sent
    assert (sent.sender, sent.to) == (f"{LEAD} (quiet)", PROXY)
    await scene.tick()  # the notice is the leader's latest word: no repeat
    assert len(scene.outbox.sent) == 1


async def test_a_leader_hung_mid_turn_is_reported_while_its_members_work(
    scene: Scene, squad_store: SquadStore, store: MessageStore
) -> None:
    await _proxied_leader(scene, squad_store, store)
    scene.leader.running = True
    scene.session.running = True
    scene.session.seen = scene.now - MIN
    await scene.tick()
    [sent] = scene.outbox.sent
    assert sent.to == PROXY
    assert sent.text.startswith(f"Session {LEAD} has been quiet")
    assert "waiting on the model" in sent.text


async def test_zero_seconds_is_off_until_it_is_set_again(scene: Scene) -> None:
    scene.session.running = True
    scene.session.seen = scene.session.worked = scene.now - 11 * MIN
    scene.notices.set_quiet_seconds(0)
    await scene.tick()
    assert scene.outbox.sent == []
    scene.notices.set_quiet_seconds(10 * MIN)
    await scene.tick()
    assert len(scene.outbox.sent) == 1
