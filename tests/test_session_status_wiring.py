"""A chat's turn starting or ending reaches the sidebar as a status frame."""

from pathlib import Path

from sqlalchemy.ext.asyncio import AsyncEngine

from chief.agent.manager import SessionManager
from chief.approvals import ApprovalBroker
from chief.boot.session_status import build_statuses
from chief.peers.wake_limit import WakeLimit
from chief.persistence.db import make_session_factory
from chief.persistence.squads import SquadStore
from chief.persistence.store import MessageStore
from tests.agent.test_session import make_manager
from tests.fakes import FakeProvider
from tests.subagents.test_subagent_instructions import make_pool
from tests.subagents.test_subagents_async import until


def _limit(store: MessageStore, manager: SessionManager) -> WakeLimit:
    """A wake limit that wakes nothing: these tests read statuses only."""
    return WakeLimit(store, manager, 6, lambda *_: None, lambda *_: False)


async def test_a_chat_taking_its_turn_lock_is_pushed_as_working(
    store: MessageStore, engine: AsyncEngine, tmp_path: Path
) -> None:
    provider = FakeProvider([])
    manager = make_manager(provider, store)
    pool = make_pool(tmp_path, provider, lambda: "")
    frames: list[dict[str, str]] = []
    build_statuses(
        manager,
        pool,
        ApprovalBroker(),
        SquadStore(make_session_factory(engine)),
        store,
        _limit(store, manager),
        frames.append,
    )
    session = await manager.get_or_create("cli:t", "cli")
    await session.lock.acquire()
    await until(lambda: len(frames) == 1)
    assert [(f["thread"], f["status"]) for f in frames] == [("cli:t", "working")]
    session.lock.release()
    await until(lambda: len(frames) == 2)
    assert frames[1]["status"] == "idle"


async def test_clearing_a_chat_pushes_away_its_error(
    store: MessageStore, engine: AsyncEngine, tmp_path: Path
) -> None:
    provider = FakeProvider([])
    manager = make_manager(provider, store)
    pool = make_pool(tmp_path, provider, lambda: "")
    frames: list[dict[str, str]] = []
    statuses = build_statuses(
        manager,
        pool,
        ApprovalBroker(),
        SquadStore(make_session_factory(engine)),
        store,
        _limit(store, manager),
        frames.append,
    )
    await store.ensure_session("cli:t", "cli")
    await store.set_error("cli:t", "error: boom")
    await statuses.refresh("cli:t")
    assert frames[-1]["status"] == "error"
    assert await manager.clear("cli:t")
    await until(lambda: len(frames) == 2)
    assert frames[-1]["status"] == "idle"


async def test_deleting_a_chat_pushes_nothing_for_it(
    store: MessageStore, engine: AsyncEngine, tmp_path: Path
) -> None:
    provider = FakeProvider([])
    manager = make_manager(provider, store)
    pool = make_pool(tmp_path, provider, lambda: "")
    frames: list[dict[str, str]] = []
    statuses = build_statuses(
        manager,
        pool,
        ApprovalBroker(),
        SquadStore(make_session_factory(engine)),
        store,
        _limit(store, manager),
        frames.append,
    )
    await store.ensure_session("cli:t", "cli")
    await store.set_error("cli:t", "error: boom")
    await statuses.refresh("cli:t")
    assert await manager.delete("cli:t")
    await statuses.aclose()
    assert [f["thread"] for f in frames] == ["cli:t"]
