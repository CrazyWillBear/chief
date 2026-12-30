"""Proxy notices: a session with a proxy has its stop and quiet notices sent there."""

import asyncio
import time
from collections.abc import Awaitable, Callable, Sequence
from types import SimpleNamespace
from typing import Any, cast

import pytest

from chief.agent.manager import SessionManager
from chief.approval_tools import CardOutcomes
from chief.approvals import Card
from chief.peers.envelope import new_id
from chief.peers.router import PeerRouter
from chief.persistence.models import PeerMessageRow
from chief.persistence.squads import SquadStore
from chief.persistence.store import MessageStore
from chief.squads.notices import QuietNotices, StopNotices, hearer_of
from chief.subagents.pool import SubagentPool
from tests.squads.test_board import LEAD, A, B
from tests.squads.test_quiet_notices import QUIET, FakeSession, Outbox, squad_store
from tests.squads.test_service import manager
from tests.squads.test_tell_on_stop import (
    FakeOutcomes,
    FakeSubagents,
    everything_idle,
)

__all__ = ["manager", "squad_store"]

PROXY = "web:proxy"
PLAIN = "web:plain"
ASKER = "web:asker"
MIN = 60


async def test_a_member_is_heard_by_its_leader_and_others_by_their_proxy(
    squad_store: SquadStore,
) -> None:
    [squad] = await squad_store.all()
    assert hearer_of(squad, A, PROXY) == LEAD
    assert hearer_of(squad, LEAD, PROXY) == PROXY
    assert hearer_of(squad, LEAD, None) is None
    assert hearer_of(None, PLAIN, PROXY) == PROXY
    assert hearer_of(None, PLAIN, None) is None


async def _read_from_proxy(store: MessageStore, who: str = PLAIN) -> None:
    """The session read mail from its proxy, so it owes the proxy a report."""
    await store.save_mail(
        PeerMessageRow(
            id=new_id(),
            sender=PROXY,
            recipient=who,
            text="do it",
            sender_label="peer",
            created_at=time.time(),
            delivered_at=time.time(),
        )
    )


@pytest.fixture
async def plain(store: MessageStore, squad_store: SquadStore) -> None:
    await store.ensure_session(PLAIN, "web")
    await store.ensure_session(PROXY, "web")
    await squad_store.set_proxy(PLAIN, PROXY)


async def test_a_proxied_session_that_stops_is_reported_to_its_proxy(
    plain: None,
    store: MessageStore,
    squad_store: SquadStore,
    manager: SessionManager,
) -> None:
    await _read_from_proxy(store)
    outbox = Outbox(store)
    notices = StopNotices(
        squad_store,
        store,
        manager,
        cast(PeerRouter, outbox),
        cast(SubagentPool, FakeSubagents()),
        cast(CardOutcomes, FakeOutcomes()),
        lambda _: [],
        everything_idle,
    )
    await notices.stopped(PLAIN, "all done", False)
    [sent] = outbox.sent
    assert (sent.sender, sent.to) == (PLAIN, PROXY)
    assert sent.text.startswith(f"Session {PLAIN} stopped")


@pytest.mark.parametrize(
    ("failed", "told"),
    [(False, None), (True, "error; members still working")],
)
async def test_a_leader_stopping_while_its_members_work_is_told_only_if_it_errored(
    store: MessageStore,
    squad_store: SquadStore,
    manager: SessionManager,
    monkeypatch: pytest.MonkeyPatch,
    failed: bool,
    told: str | None,
) -> None:
    await store.ensure_session(PROXY, "web")
    await squad_store.set_proxy(LEAD, PROXY)
    await _read_from_proxy(store, LEAD)
    working = SimpleNamespace(busy=True, outcome_queued=False)
    monkeypatch.setattr(
        manager, "peek", lambda thread: working if thread == A else None
    )
    outbox = Outbox(store)
    notices = StopNotices(
        squad_store,
        store,
        manager,
        cast(PeerRouter, outbox),
        cast(SubagentPool, FakeSubagents()),
        cast(CardOutcomes, FakeOutcomes()),
        lambda _: [],
        everything_idle,
    )
    await notices.stopped(LEAD, "I gave A the job", failed)
    if told is None:
        assert outbox.sent == []  # settled() reports the finish once they are done
    else:
        [sent] = outbox.sent
        assert (sent.sender, sent.to) == (f"{LEAD} ({told})", PROXY)
        assert f"Session {LEAD} stopped: {told}." in sent.text


@pytest.mark.parametrize("waits_on", ["subagents", "held card"])
async def test_a_leader_is_not_finished_while_a_member_waits_on_subagents_or_a_card(
    store: MessageStore,
    squad_store: SquadStore,
    manager: SessionManager,
    waits_on: str,
) -> None:
    await store.ensure_session(PROXY, "web")
    await squad_store.set_proxy(LEAD, PROXY)
    await _read_from_proxy(store, LEAD)
    outbox = Outbox(store)
    subagents = SimpleNamespace(
        live=lambda key, ending=False: waits_on == "subagents" and key == A
    )
    held: list[Card] = (
        [cast(Card, SimpleNamespace(id=7, held=True))]
        if waits_on == "held card"
        else []
    )
    notices = StopNotices(
        squad_store,
        store,
        manager,
        cast(PeerRouter, outbox),
        cast(SubagentPool, subagents),
        cast(CardOutcomes, FakeOutcomes()),
        lambda key: held if key == A else [],
        everything_idle,
    )
    await notices.stopped(LEAD, "I gave A the job", False)
    assert outbox.sent == []


async def test_once_the_proxy_is_off_a_stop_is_not_reported(
    plain: None,
    store: MessageStore,
    squad_store: SquadStore,
    manager: SessionManager,
) -> None:
    await _read_from_proxy(store)
    await squad_store.set_proxy(PLAIN, None)
    outbox = Outbox(store)
    notices = StopNotices(
        squad_store,
        store,
        manager,
        cast(PeerRouter, outbox),
        cast(SubagentPool, FakeSubagents()),
        cast(CardOutcomes, FakeOutcomes()),
        lambda _: [],
        everything_idle,
    )
    await notices.stopped(PLAIN, "all done", False)
    assert outbox.sent == []


async def test_a_proxied_session_gone_quiet_is_reported_to_its_proxy(
    plain: None,
    store: MessageStore,
    squad_store: SquadStore,
    manager: SessionManager,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    now = time.time()
    session = FakeSession(
        running=True,
        current_tool="shell",
        seen=now - 11 * MIN,
        worked=now - 11 * MIN,
    )
    monkeypatch.setattr(
        manager, "peek", lambda thread: session if thread == PLAIN else None
    )
    outbox = Outbox(store)
    clock = [now]
    notices = QuietNotices(
        squad_store,
        store,
        cast(PeerRouter, outbox),
        manager,
        lambda key: [],
        lambda key: False,
        QUIET,
        clock=lambda: clock[0],
    )
    await notices.tick()
    [sent] = outbox.sent
    assert (sent.sender, sent.to) == (f"{PLAIN} (quiet)", PROXY)
    assert sent.text.startswith(f"Session {PLAIN} has been quiet")


async def test_once_the_proxy_is_off_a_quiet_session_gets_no_more_notices(
    plain: None,
    store: MessageStore,
    squad_store: SquadStore,
    manager: SessionManager,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    now = time.time()
    session = FakeSession(
        running=True,
        current_tool="shell",
        seen=now - 11 * MIN,
        worked=now - 11 * MIN,
    )
    monkeypatch.setattr(
        manager, "peek", lambda thread: session if thread == PLAIN else None
    )
    outbox = Outbox(store)
    notices = QuietNotices(
        squad_store,
        store,
        cast(PeerRouter, outbox),
        manager,
        lambda key: [],
        lambda key: False,
        QUIET,
        clock=lambda: now,
    )
    await notices.tick()
    [_] = outbox.sent
    await squad_store.set_proxy(PLAIN, None)
    # A new quiet spell, which the proxy would have been told of.
    session.seen = session.worked = now - 30 * MIN
    await notices.tick()
    assert len(outbox.sent) == 1


async def test_an_asker_of_a_leader_stopped_mid_work_is_told_once_it_finishes(
    store: MessageStore,
    squad_store: SquadStore,
    manager: SessionManager,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    await store.ensure_session(PROXY, "web")
    await store.ensure_session(ASKER, "web")
    await squad_store.set_proxy(LEAD, PROXY)
    await _read_from_proxy(store, LEAD)
    await store.save_mail(
        PeerMessageRow(
            id=new_id(),
            sender=ASKER,
            recipient=LEAD,
            text="status?",
            sender_label="peer",
            created_at=time.time(),
            delivered_at=time.time(),
            tell_on_stop=True,
        )
    )
    working: dict[str, Any] = {A: SimpleNamespace(busy=True, outcome_queued=False)}
    monkeypatch.setattr(manager, "peek", lambda thread: working.get(thread))

    async def idle(keys: Sequence[str]) -> bool:
        return not any(key in working for key in keys)

    outbox = Outbox(store)
    notices = StopNotices(
        squad_store,
        store,
        manager,
        cast(PeerRouter, outbox),
        cast(SubagentPool, FakeSubagents()),
        cast(CardOutcomes, FakeOutcomes()),
        lambda _: [],
        cast(Callable[[Sequence[str]], Awaitable[bool]], idle),
    )
    await notices.stopped(LEAD, "I gave A the job", False)
    assert outbox.announced == [] and outbox.sent == []
    working.clear()
    await notices.stopped(A, "done", False)
    await notices.settled(A)
    await notices.settled(A)
    assert [to for *_, to in outbox.announced] == [[ASKER]]
    [finished] = outbox.sent
    assert (finished.sender, finished.to) == (LEAD, PROXY)
    assert f"Session {LEAD} stopped: finished." in finished.text


async def test_two_members_stopping_together_tell_the_proxy_finished_once(
    store: MessageStore,
    squad_store: SquadStore,
    manager: SessionManager,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    [squad] = await squad_store.all()
    await squad_store.add_member(squad.id, B, made=True)
    await store.ensure_session(PROXY, "web")
    await squad_store.set_proxy(LEAD, PROXY)
    await _read_from_proxy(store, LEAD)
    working: dict[str, Any] = {
        A: SimpleNamespace(busy=True, outcome_queued=False),
        B: SimpleNamespace(busy=True, outcome_queued=False),
    }
    monkeypatch.setattr(manager, "peek", lambda thread: working.get(thread))

    async def idle(keys: Sequence[str]) -> bool:
        await asyncio.sleep(0)  # Both members' stops judge the leader at once.
        return not any(key in working for key in keys)

    outbox = Outbox(store)
    notices = StopNotices(
        squad_store,
        store,
        manager,
        cast(PeerRouter, outbox),
        cast(SubagentPool, FakeSubagents()),
        cast(CardOutcomes, FakeOutcomes()),
        lambda _: [],
        cast(Callable[[Sequence[str]], Awaitable[bool]], idle),
    )
    await notices.stopped(LEAD, "I gave A and B the job", False)
    working.clear()
    await asyncio.gather(notices.settled(A), notices.settled(B))
    [finished] = outbox.sent
    assert f"Session {LEAD} stopped: finished." in finished.text
