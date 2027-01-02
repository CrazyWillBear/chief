"""Guarded sessions: no one deletes one, and only the owner clears or unguards it."""

import asyncio
from functools import partial
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine

from chief.agent.wipe import ShieldedError
from chief.owner import owner_thread
from chief.persistence.db import init_schema, make_engine, make_session_factory
from chief.persistence.models import ScheduleRow
from chief.persistence.store import MessageStore
from tests.agent.test_session_tools import CTX, call, make_registry

HANDLE = "+15550000001"
SAID = [{"role": "user", "content": "hi"}]
REFUSED = "error: web:a is guarded; only the owner can remove it."


@pytest.fixture
async def said(store: MessageStore) -> MessageStore:
    """``web:a`` exists and holds a message."""
    await store.ensure_session("web:a", "web")
    await store.append("web:a", SAID)
    return store


@pytest.mark.parametrize("action", ["delete", "clear"])
@pytest.mark.parametrize("live", [True, False])
async def test_an_agent_cannot_wipe_a_guarded_session(
    said: MessageStore, action: str, live: bool
) -> None:
    registry, manager = make_registry(said)
    if live:
        await manager.get_or_create("web:a", "web")
    assert await manager.set_shielded("web:a", True)

    assert await registry.dispatch(call(action, thread_key="web:a"), CTX) == REFUSED
    assert await said.load("web:a") == SAID

    assert await manager.set_shielded("web:a", False)
    done = await registry.dispatch(call(action, thread_key="web:a"), CTX)
    assert done.startswith("session 'web:a' ")
    assert await said.load("web:a") == []


async def test_only_the_owner_may_clear_a_guarded_session_and_no_one_delete_it(
    said: MessageStore,
) -> None:
    _, manager = make_registry(said)
    await manager.set_shielded("web:a", True)

    # Whoever does not say it acts for the owner is refused.
    for wipe in (manager.clear, manager.delete, manager.refresh):
        with pytest.raises(ShieldedError):
            await wipe("web:a")
    assert await said.load("web:a") == SAID

    assert await manager.clear("web:a", actor="owner")
    assert await said.shielded("web:a")  # a clear keeps the guard
    with pytest.raises(ShieldedError):  # a delete spares it, whoever asks
        await manager.delete("web:a")
    await manager.set_shielded("web:a", False)
    assert await manager.delete("web:a")
    await said.ensure_session("web:a", "web")
    assert not await said.shielded("web:a")  # its name does not


async def test_guarding_waits_out_a_wipe_and_then_finds_no_session(
    said: MessageStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    _, manager = make_registry(said)
    deleting, go_on = asyncio.Event(), asyncio.Event()
    real = said.delete_session

    async def slow(thread_key: str, **options: Any) -> list[ScheduleRow]:
        deleting.set()
        await go_on.wait()
        return await real(thread_key, **options)

    monkeypatch.setattr(said, "delete_session", slow)
    delete = asyncio.create_task(manager.delete("web:a"))
    await deleting.wait()
    guard = asyncio.create_task(manager.set_shielded("web:a", True))
    await asyncio.sleep(0)
    go_on.set()
    # Never "guarded" for a session that is about to go.
    assert await delete is True
    assert await guard is False


async def test_the_list_says_who_is_guarded_and_no_unknown_session_can_be(
    said: MessageStore,
) -> None:
    _, manager = make_registry(said)
    await manager.set_shielded("web:a", True)
    assert not await manager.set_shielded("web:nope", True)
    [row] = await manager.list_sessions()
    assert row["shielded"] is True


async def test_the_agent_has_no_way_to_switch_the_guard(said: MessageStore) -> None:
    registry, manager = make_registry(said)
    await manager.set_shielded("web:a", True)
    for action in ("guard", "unguard", "shield"):
        reply = await registry.dispatch(call(action, thread_key="web:a"), CTX)
        assert "unknown action" in reply
    await registry.dispatch(call("create", thread_key="web:a", shielded=False), CTX)
    assert await said.shielded("web:a")


def own_store(engine: AsyncEngine) -> MessageStore:
    own = partial(owner_thread, owner_handles=(HANDLE,))
    return MessageStore(make_session_factory(engine), own)


async def test_the_owners_threads_start_guarded(engine: AsyncEngine) -> None:
    store = own_store(engine)
    for thread, channel in (
        ("web:main", "web"),
        (HANDLE, "imessage"),
        ("web:a", "web"),
        ("+15559990000", "imessage"),
        ("cli:t", "cli"),
    ):
        await store.ensure_session(thread, channel)
    guarded = {r["thread"] for r in await store.list_sessions() if r["shielded"]}
    assert guarded == {"web:main", HANDLE}


async def test_boot_guards_the_owners_old_threads_and_keeps_a_choice(
    tmp_path: Path,
) -> None:
    engine = make_engine(tmp_path / "old.db")
    async with engine.begin() as conn:
        await conn.execute(
            text(
                "CREATE TABLE sessions (thread_key VARCHAR NOT NULL PRIMARY KEY, "
                "channel VARCHAR NOT NULL, created_at DATETIME NOT NULL)"
            )
        )
        for thread, channel in (
            ("web:main", "web"),
            (HANDLE, "imessage"),
            ("web:a", "web"),
        ):
            await conn.execute(
                text("INSERT INTO sessions VALUES (:t, :c, '2026-01-01')"),
                {"t": thread, "c": channel},
            )
    await init_schema(engine)
    store = own_store(engine)
    assert not await store.shielded("web:main")

    await store.start_owner_threads()
    assert await store.shielded("web:main") and await store.shielded(HANDLE)
    assert await store.verified("web:main") and await store.verified(HANDLE)
    assert not await store.shielded("web:a") and not await store.verified("web:a")

    await store.set_shielded("web:main", False)
    await store.set_shielded(HANDLE, False)
    await store.start_owner_threads()  # the next boot
    assert await store.shielded("web:main")
    assert not await store.shielded(HANDLE)
    await engine.dispose()


async def test_an_upgrade_keeps_an_owner_thread_the_owner_had_unguarded(
    tmp_path: Path,
) -> None:
    engine = make_engine(tmp_path / "old.db")
    async with engine.begin() as conn:  # a database from before verified existed
        await conn.execute(
            text(
                "CREATE TABLE sessions (thread_key VARCHAR NOT NULL PRIMARY KEY, "
                "channel VARCHAR NOT NULL, created_at DATETIME NOT NULL, "
                "shielded BOOLEAN)"
            )
        )
        await conn.execute(
            text("INSERT INTO sessions VALUES ('web:main', 'web', '2026-01-01', 0)")
        )
        await conn.execute(
            text("INSERT INTO sessions VALUES (:t, 'imessage', '2026-01-01', 0)"),
            {"t": HANDLE},
        )
    await init_schema(engine)
    store = own_store(engine)
    await store.start_owner_threads()

    assert await store.shielded("web:main") and await store.verified("web:main")
    assert not await store.shielded(HANDLE)
    async with engine.connect() as conn:
        rows = await conn.execute(text("SELECT thread_key, verified FROM sessions"))
        flags = {(key, flag) for key, flag in rows.all()}
    assert flags == {("web:main", 1), (HANDLE, 0)}
    await engine.dispose()
