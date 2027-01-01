"""tell_on_stop: a session that asks to be told once when another next stops (#475)."""

import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from types import SimpleNamespace
from typing import cast

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine

from chief.agent.manager import SessionManager
from chief.approval_tools import CardOutcomes
from chief.approvals import Card
from chief.peers.envelope import CHIEF, new_id
from chief.peers.router import PeerRouter
from chief.persistence.db import init_schema
from chief.persistence.models import PeerMessageRow
from chief.persistence.squads import SquadStore
from chief.persistence.store import MessageStore
from chief.squads.notices import StopNotices
from chief.subagents.pool import SubagentPool
from tests.squads.test_quiet_notices import Outbox, squad_store
from tests.squads.test_service import manager

__all__ = ["manager", "squad_store"]

TARGET = "web:target"
ASKER = "web:asker"


class FakeOutcomes:
    """The target's parked cards; a test adds or clears them."""

    def __init__(self) -> None:
        self.cards: list[SimpleNamespace] = []

    def waiting(self, thread_key: str) -> list[SimpleNamespace]:
        return self.cards


class FakeSubagents:
    """Whether the target has subagents running; a test sets it."""

    def __init__(self) -> None:
        self.running = False

    def live(self, thread_key: str, ending: bool = False) -> bool:
        return self.running


@dataclass
class Stops:
    store: MessageStore
    squads: SquadStore
    manager: SessionManager
    outbox: Outbox
    outcomes: FakeOutcomes
    subagents: FakeSubagents
    notices: StopNotices

    def restarted(self) -> StopNotices:
        """A stop-notice check built as after a restart, on the same database."""
        return _notices(
            self.squads,
            self.store,
            self.manager,
            self.outbox,
            self.outcomes,
            self.subagents,
        )

    async def stop(self, thread: str = TARGET, *, failed: bool = False) -> None:
        await self.notices.stopped(thread, "final words", failed)

    async def ask(self, *, read: bool = True) -> None:
        """Save a message from the asker that asks to be told when the target stops."""
        await self.store.save_mail(
            PeerMessageRow(
                id=new_id(),
                sender=ASKER,
                recipient=TARGET,
                text="status?",
                sender_label="peer",
                created_at=time.time(),
                delivered_at=time.time() if read else None,
                tell_on_stop=True,
            )
        )

    async def told(self, asker: str) -> list[PeerMessageRow]:
        """The stop notices saved for an asker, read or not."""
        return [r for r in await self.store.unread_mail(asker) if r.sender == CHIEF]


async def everything_idle(keys: Sequence[str]) -> bool:
    """A squad with nothing running or waiting, for the stop notices' settling."""
    return True


def _notices(
    squads: SquadStore,
    store: MessageStore,
    manager: SessionManager,
    outbox: Outbox,
    outcomes: FakeOutcomes,
    subagents: FakeSubagents,
) -> StopNotices:
    return StopNotices(
        squads,
        store,
        manager,
        cast(PeerRouter, outbox),
        cast(SubagentPool, subagents),
        cast(CardOutcomes, outcomes),
        cast(Callable[[str], Sequence[Card]], outcomes.waiting),
        everything_idle,
    )


@pytest.fixture
async def stops(
    store: MessageStore, squad_store: SquadStore, manager: SessionManager
) -> Stops:
    await store.ensure_session(TARGET, "web")
    await store.ensure_session(ASKER, "web")
    outbox = Outbox(store)
    outcomes, subagents = FakeOutcomes(), FakeSubagents()
    notices = _notices(squad_store, store, manager, outbox, outcomes, subagents)
    return Stops(store, squad_store, manager, outbox, outcomes, subagents, notices)


async def test_an_asker_is_told_once_when_the_target_next_stops(stops: Stops) -> None:
    await stops.ask()
    await stops.stop()
    assert [to for *_, to in stops.outbox.announced] == [[ASKER]]
    await stops.stop()
    assert len(stops.outbox.announced) == 1


async def test_the_notice_says_what_stopped_and_why_but_not_its_words(
    stops: Stops,
) -> None:
    await stops.ask()
    await stops.notices.stopped(TARGET, "the secret answer", False)
    [notice] = await stops.told(ASKER)
    assert TARGET in notice.text and "finished" in notice.text
    assert "send_msg" in notice.text
    assert "secret answer" not in notice.text


async def test_an_error_stop_is_named_as_an_error(stops: Stops) -> None:
    await stops.ask()
    await stops.stop(failed=True)
    [notice] = await stops.told(ASKER)
    assert "error" in notice.text and "finished" not in notice.text


async def test_a_message_the_target_has_not_read_asks_nothing_yet(stops: Stops) -> None:
    await stops.ask(read=False)
    await stops.stop()
    assert stops.outbox.announced == []


async def test_a_pause_is_not_a_stop_and_the_ask_waits_for_the_real_one(
    stops: Stops, manager: SessionManager, monkeypatch: pytest.MonkeyPatch
) -> None:
    await stops.ask()
    paused = SimpleNamespace(outcome_queued=True)
    monkeypatch.setattr(manager, "peek", lambda thread: paused)
    await stops.stop()
    assert stops.outbox.announced == []
    monkeypatch.setattr(manager, "peek", lambda thread: None)
    await stops.stop()
    assert len(stops.outbox.announced) == 1


async def test_a_pause_with_an_open_card_answers_no_ask_until_the_real_stop(
    stops: Stops,
) -> None:
    await stops.ask()
    stops.outcomes.cards.append(SimpleNamespace(id=7, held=False))
    await stops.stop()  # the card is still open: a pause, not a stop
    assert stops.outbox.announced == []
    stops.outcomes.cards.clear()
    await stops.stop()
    assert [to for *_, to in stops.outbox.announced] == [[ASKER]]


async def test_a_pause_with_subagents_running_answers_no_ask_until_the_real_stop(
    stops: Stops,
) -> None:
    await stops.ask()
    stops.subagents.running = True
    await stops.stop()
    assert stops.outbox.announced == []
    stops.subagents.running = False
    await stops.stop()
    assert len(stops.outbox.announced) == 1


async def test_unread_mail_means_the_target_is_not_stopping(stops: Stops) -> None:
    await stops.ask()
    await stops.store.save_mail(
        PeerMessageRow(
            id=new_id(),
            sender="web:other",
            recipient=TARGET,
            text="more",
            sender_label="peer",
            created_at=time.time(),
        )
    )
    await stops.stop()
    assert stops.outbox.announced == []


async def test_a_held_turn_in_a_stopped_squad_is_not_a_stop(
    stops: Stops, manager: SessionManager, monkeypatch: pytest.MonkeyPatch
) -> None:
    await stops.ask()

    async def stopped(thread: str) -> bool:
        return True

    monkeypatch.setattr(manager, "stopped", stopped)
    await stops.stop()
    assert stops.outbox.announced == []


async def test_a_temporary_session_that_finishes_is_a_stop(stops: Stops) -> None:
    job_squad = await stops.squads.insert("job", "web:boss", made=True)
    await stops.squads.add_member(job_squad.id, TARGET, made=True, temporary=True)
    job = next(s for s in await stops.squads.all() if s.name == "job")
    await stops.ask()
    await stops.squads.finished.finish(job, TARGET, time.time(), [], [])
    await stops.stop()
    assert [to for *_, to in stops.outbox.announced] == [[ASKER]]


async def test_a_proxy_that_asked_gets_the_stop_notice_and_no_second_one(
    stops: Stops,
) -> None:
    await stops.squads.set_proxy(TARGET, ASKER)
    await stops.ask()
    await stops.stop()
    assert [m.to for m in stops.outbox.sent] == [ASKER]
    assert stops.outbox.announced == []
    assert await stops.store.watchers(TARGET) == []


async def test_a_deleted_asker_gets_nothing_and_its_ask_is_cleared(
    stops: Stops,
) -> None:
    await stops.ask()
    await stops.store.delete_session(ASKER)
    await stops.stop()
    assert stops.outbox.announced == []
    assert await stops.store.watchers(TARGET) == []


async def test_a_deleted_target_leaves_no_ask_behind(stops: Stops) -> None:
    await stops.ask()
    await stops.store.delete_session(TARGET)
    assert await stops.store.watchers(TARGET) == []
    await stops.stop()
    assert stops.outbox.announced == []


async def test_a_restart_neither_repeats_a_notice_nor_loses_a_due_one(
    stops: Stops,
) -> None:
    await stops.ask()
    await stops.restarted().stopped(TARGET, "final words", False)
    assert len(stops.outbox.announced) == 1
    await stops.stop()  # the check from before the restart, now stale
    assert len(stops.outbox.announced) == 1


async def test_a_database_from_before_the_column_asks_nothing(
    engine: AsyncEngine, store: MessageStore
) -> None:
    async with engine.begin() as conn:
        await conn.execute(text("ALTER TABLE peer_messages DROP COLUMN tell_on_stop"))
        await conn.execute(text("PRAGMA user_version = 0"))  # from before versions
    await init_schema(engine)
    assert await store.watchers(TARGET) == []
