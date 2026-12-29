"""Quiet notices: a squad member that goes quiet tells its leader once (#475)."""

import asyncio
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import cast

import pytest
from sqlalchemy.ext.asyncio import AsyncEngine

from chief.adapters.base import OWNER, SYSTEM, Message
from chief.agent.manager import SessionManager
from chief.approvals import Card
from chief.peers.envelope import PeerMessage, mail_row, new_id
from chief.peers.router import PeerRouter
from chief.persistence.db import make_session_factory
from chief.persistence.models import PeerMessageRow
from chief.persistence.squads import SquadStore
from chief.persistence.store import MessageStore
from chief.squads.notices import QUIET_CUTOFF_SECONDS, QuietNotices
from tests.fakes import FakeProvider, text_turn, tool_turn
from tests.peers.test_peers import Ticks
from tests.squads.test_board import LEAD, A
from tests.squads.test_service import manager
from tests.squads.test_squad_cards import web_squad

__all__ = ["manager"]

MIN = 60
QUIET = 10 * MIN


@dataclass
class FakeSession:
    """A member's live session, as its quiet check reads it."""

    busy: bool = False
    current_tool: str | None = None
    seen: float | None = None
    worked: float | None = None
    typed: bool = False
    # Answers for the next reads, in order; after them, ``seen`` and ``worked``.
    reads: list[tuple[float | None, float | None]] = field(default_factory=list)

    def opened_by_owner_text(self) -> bool:
        return self.typed

    async def activity(self) -> tuple[float | None, float | None]:
        if self.reads:
            return self.reads.pop(0)
        return self.seen, self.worked


class Outbox:
    """Saves each notice as the router does, in place of waking the leader."""

    def __init__(self, store: MessageStore) -> None:
        self.store = store
        self.sent: list[PeerMessage] = []

    async def deliver(
        self, message: PeerMessage, channel: str, rendered: str, label: str
    ) -> None:
        self.sent.append(message)
        await self.store.save_mail(mail_row(message, rendered, label))


@dataclass
class Scene:
    now: float
    session: FakeSession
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
    now = time.time()
    session = FakeSession()
    cards: list[Card] = []
    subagents: set[str] = set()
    outbox = Outbox(store)
    clock = [now]
    monkeypatch.setattr(
        manager, "peek", lambda thread: session if thread == A else None
    )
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
    return Scene(now, session, cards, subagents, outbox, notices, clock, store)


def _card(thread: str, card_id: int, shown_in: str, *, held: bool = False) -> Card:
    card = Card(card_id, thread, "run it?", asyncio.get_running_loop().create_future())
    card.shown_in = shown_in
    card.notice = "rm -rf" if held else ""
    return card


async def test_a_member_quiet_in_a_tool_call_gets_one_notice_naming_it(
    scene: Scene,
) -> None:
    scene.session.busy = True
    scene.session.current_tool = "shell"
    scene.session.seen = scene.now - 11 * MIN
    await scene.tick()
    [sent] = scene.outbox.sent
    assert (sent.sender, sent.to) == (f"{A} (quiet)", LEAD)
    assert "has been quiet for 11 minutes: running shell." in sent.text
    await scene.tick()  # the notice is the leader's latest word: no repeat
    assert len(scene.outbox.sent) == 1


async def test_a_member_quiet_while_the_model_thinks_names_the_model(
    scene: Scene,
) -> None:
    scene.session.busy = True
    scene.session.seen = scene.now - 11 * MIN
    await scene.tick()
    [sent] = scene.outbox.sent
    assert "has been quiet for 11 minutes: waiting on the model." in sent.text


async def test_a_member_still_producing_output_gets_no_notice(scene: Scene) -> None:
    scene.session.busy = True
    scene.session.current_tool = "shell"
    scene.session.seen = scene.now - 1 * MIN
    await scene.tick()
    assert scene.outbox.sent == []


async def test_a_leader_told_since_the_last_output_gets_no_notice(
    scene: Scene,
) -> None:
    scene.session.busy = True
    scene.session.seen = scene.now - 11 * MIN
    await scene.mail(A, LEAD, scene.now - 5 * MIN)
    await scene.tick()
    assert scene.outbox.sent == []


async def test_a_member_that_acts_again_and_goes_quiet_is_reported_again(
    scene: Scene,
) -> None:
    scene.session.busy = True
    scene.session.current_tool = "shell"
    scene.session.seen = scene.now - 11 * MIN
    await scene.tick()
    scene.session.seen = scene.now + 1 * MIN  # it output again after the notice
    await scene.tick(after=12 * MIN)
    assert len(scene.outbox.sent) == 2


async def test_a_stopped_squad_gets_no_notice(
    scene: Scene, monkeypatch: pytest.MonkeyPatch, manager: SessionManager
) -> None:
    async def stopped(thread: str) -> bool:
        return True

    monkeypatch.setattr(manager, "stopped", stopped)
    scene.session.busy = True
    scene.session.current_tool = "shell"
    scene.session.seen = scene.now - 11 * MIN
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
    await scene.mail(A, LEAD, scene.now - 12 * MIN)  # the report, made earlier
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
    scene.session.busy = True
    scene.session.current_tool = "shell"
    scene.session.seen = old
    scene.session.worked = old
    await scene.tick()
    assert scene.outbox.sent == []


async def test_a_turn_opened_by_the_owners_typed_text_gets_no_notice(
    scene: Scene,
) -> None:
    scene.session.busy = True
    scene.session.current_tool = "shell"
    scene.session.seen = scene.now - 11 * MIN
    scene.session.typed = True
    await scene.tick()
    assert scene.outbox.sent == []


async def test_a_held_call_is_not_repeated_to_its_leader(scene: Scene) -> None:
    scene.cards.append(_card(A, 1, A, held=True))
    scene.session.busy = True
    scene.session.current_tool = "shell"
    scene.session.seen = scene.now - 11 * MIN
    await scene.tick()
    assert scene.outbox.sent == []


async def test_an_approval_the_leader_already_has_is_not_repeated(
    scene: Scene,
) -> None:
    scene.cards.append(_card(A, 1, LEAD))
    scene.session.busy = True
    scene.session.current_tool = "shell"
    scene.session.seen = scene.now - 11 * MIN
    await scene.tick()
    assert scene.outbox.sent == []


async def test_an_approval_only_the_owner_sees_is_named(scene: Scene) -> None:
    scene.cards.append(_card(A, 1, A))
    scene.session.busy = True
    scene.session.current_tool = "shell"
    scene.session.seen = scene.now - 11 * MIN
    await scene.tick()
    [sent] = scene.outbox.sent
    assert "running shell; waiting for approval #1." in sent.text


async def test_running_subagents_are_named_in_the_notice(scene: Scene) -> None:
    scene.subagents.add(A)
    scene.session.busy = True
    scene.session.current_tool = "shell"
    scene.session.seen = scene.now - 11 * MIN
    await scene.tick()
    [sent] = scene.outbox.sent
    assert "running shell; subagents still running." in sent.text


async def test_an_output_seen_just_before_sending_cancels_the_notice(
    scene: Scene,
) -> None:
    scene.session.busy = True
    scene.session.current_tool = "shell"
    scene.session.reads = [
        (scene.now - 11 * MIN, None),  # the check
        (scene.now, None),  # the re-read just before sending: it output again
    ]
    await scene.tick()
    assert scene.outbox.sent == []


async def test_a_quiet_notice_leaves_the_stop_notice_owed(scene: Scene) -> None:
    # The leader's task was read after the member joined the squad.
    await scene.mail(LEAD, A, time.time())
    scene.session.busy = True
    scene.session.current_tool = "shell"
    scene.session.seen = scene.now - 11 * MIN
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
        seen, worked = await session.activity()
        assert seen is not None and worked is None
        assert session.opened_by_owner_text()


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
        _, worked = await session.activity()
        assert worked is not None
        assert not session.opened_by_owner_text()


async def test_after_a_restart_the_newest_message_stands_in_for_output(
    manager: SessionManager, store: MessageStore
) -> None:
    await store.append(A, [{"role": "user", "content": "work on it"}])
    session = await manager.get_or_create(A, "web")
    seen, worked = await session.activity()
    assert seen is not None and seen == worked
    assert abs(seen - time.time()) < 60
