"""Proxy notices: a session with a proxy has its stop and quiet notices sent there."""

import time
from typing import cast

import pytest

from chief.agent.manager import SessionManager
from chief.approval_tools import CardOutcomes
from chief.peers.envelope import new_id
from chief.peers.router import PeerRouter
from chief.persistence.models import PeerMessageRow
from chief.persistence.squads import SquadStore
from chief.persistence.store import MessageStore
from chief.squads.notices import QuietNotices, StopNotices, hearer_of
from chief.subagents.pool import SubagentPool
from tests.squads.test_board import LEAD, A
from tests.squads.test_quiet_notices import QUIET, FakeSession, Outbox, squad_store
from tests.squads.test_service import manager
from tests.squads.test_tell_on_stop import NoOutcomes, NoSubagents

__all__ = ["manager", "squad_store"]

PROXY = "web:proxy"
PLAIN = "web:plain"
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


async def _read_from_proxy(store: MessageStore) -> None:
    """The plain session read mail from its proxy, so it owes the proxy a report."""
    await store.save_mail(
        PeerMessageRow(
            id=new_id(),
            sender=PROXY,
            recipient=PLAIN,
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
        cast(SubagentPool, NoSubagents()),
        cast(CardOutcomes, NoOutcomes()),
    )
    await notices.stopped(PLAIN, "all done", False)
    [sent] = outbox.sent
    assert (sent.sender, sent.to) == (PLAIN, PROXY)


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
        cast(SubagentPool, NoSubagents()),
        cast(CardOutcomes, NoOutcomes()),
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
