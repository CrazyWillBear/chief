"""Schema-init reconciles additive columns on an existing database.

``create_all`` only creates absent tables; it never alters an existing one. An
in-place update that adds a column to a model would then be missing
from a database created before the change and crash every query against it
(the mini's ``schedules.command`` crash, 2026-07-20). ``init_schema`` must add
back the safe (nullable) columns so an additive change survives without a reset.
"""

from collections.abc import AsyncIterator
from pathlib import Path

import pytest
from sqlalchemy import Connection, inspect, text
from sqlalchemy.ext.asyncio import AsyncEngine

from chief.persistence.db import init_schema, make_engine, make_session_factory
from chief.persistence.store import MessageStore


def _columns(sync_conn: Connection, table: str) -> set[str]:
    return {c["name"] for c in inspect(sync_conn).get_columns(table)}


@pytest.fixture
async def legacy_engine(tmp_path: Path) -> AsyncIterator[AsyncEngine]:
    """An engine whose ``schedules`` table predates the ``command`` column."""
    engine = make_engine(tmp_path / "legacy.db")
    async with engine.begin() as conn:
        await conn.execute(
            text(
                "CREATE TABLE schedules ("
                "id INTEGER NOT NULL PRIMARY KEY, "
                "description VARCHAR NOT NULL, "
                "spec VARCHAR NOT NULL, "
                "wake_channel VARCHAR NOT NULL, "
                "wake_thread VARCHAR NOT NULL, "
                "prompt VARCHAR NOT NULL, "
                "enabled BOOLEAN NOT NULL, "
                "created_at DATETIME NOT NULL)"
            )
        )
        await conn.execute(
            text(
                "INSERT INTO schedules "
                "(id, description, spec, wake_channel, wake_thread, prompt, "
                "enabled, created_at) VALUES "
                "(1, 'd', '* * * * *', 'web', 't', 'hi', 1, '2026-01-01')"
            )
        )
    yield engine
    await engine.dispose()


async def test_init_schema_adds_missing_nullable_column(
    legacy_engine: AsyncEngine,
) -> None:
    async with legacy_engine.begin() as conn:
        before = await conn.run_sync(_columns, "schedules")
    assert "command" not in before

    await init_schema(legacy_engine)

    async with legacy_engine.begin() as conn:
        after = await conn.run_sync(_columns, "schedules")
    assert "command" in after


async def test_init_schema_preserves_existing_rows(legacy_engine: AsyncEngine) -> None:
    await init_schema(legacy_engine)
    async with legacy_engine.begin() as conn:
        row = (
            await conn.execute(
                text("SELECT description, command FROM schedules WHERE id = 1")
            )
        ).one()
    assert row.description == "d"
    assert row.command is None


async def test_a_legacy_sessions_table_with_dropped_columns_still_inserts(
    tmp_path: Path,
) -> None:
    engine = make_engine(tmp_path / "old.db")
    async with engine.begin() as conn:
        await conn.execute(
            text(
                "CREATE TABLE sessions (thread_key VARCHAR NOT NULL PRIMARY KEY, "
                "channel VARCHAR NOT NULL, model_override VARCHAR, "
                "effort_override VARCHAR, created_at DATETIME NOT NULL)"
            )
        )
        await conn.execute(
            text(
                "INSERT INTO sessions VALUES ('cli:t', 'cli', NULL, NULL, '2026-01-01')"
            )
        )
    await init_schema(engine)
    store = MessageStore(make_session_factory(engine))
    # The legacy model_override and effort_override columns are no longer
    # mapped; inserts must cope with them as nullable leftovers.
    assert await store.ensure_session("cli:new", "cli")
    assert await store.channel("cli:t") == "cli"
    await engine.dispose()


async def test_a_legacy_sessions_table_with_mcp_columns_still_takes_new_rows(
    tmp_path: Path,
) -> None:
    """A database from when the MCP globs were columns still takes new rows."""
    engine = make_engine(tmp_path / "old.db")
    async with engine.begin() as conn:
        await conn.execute(
            text(
                "CREATE TABLE sessions (thread_key VARCHAR NOT NULL PRIMARY KEY, "
                "channel VARCHAR NOT NULL, model_override VARCHAR, "
                "mcp_tools JSON, mcp_hidden JSON, created_at DATETIME NOT NULL)"
            )
        )
        await conn.execute(
            text(
                "INSERT INTO sessions VALUES "
                "('cli:t', 'cli', NULL, '[\"mcp_big_*\"]', NULL, '2026-01-01')"
            )
        )
    await init_schema(engine)
    store = MessageStore(make_session_factory(engine))
    assert await store.ensure_session("cli:new", "cli")
    await engine.dispose()


async def test_init_schema_is_idempotent(legacy_engine: AsyncEngine) -> None:
    await init_schema(legacy_engine)
    await init_schema(legacy_engine)  # second run must not raise
    async with legacy_engine.begin() as conn:
        cols = await conn.run_sync(_columns, "schedules")
    assert "command" in cols


@pytest.fixture
async def legacy_squad_engine(tmp_path: Path) -> AsyncIterator[AsyncEngine]:
    """An engine whose ``spend`` and ``squads`` tables predate the new columns."""
    engine = make_engine(tmp_path / "squads.db")
    async with engine.begin() as conn:
        await conn.execute(
            text(
                "CREATE TABLE spend (id INTEGER NOT NULL PRIMARY KEY, "
                "thread_key VARCHAR NOT NULL, cost FLOAT NOT NULL, "
                "created_at DATETIME NOT NULL)"
            )
        )
        await conn.execute(
            text(
                "INSERT INTO spend (id, thread_key, cost, created_at) "
                "VALUES (1, 'web:t', 0.5, '2026-01-01')"
            )
        )
        await conn.execute(
            text(
                "CREATE TABLE squads (id INTEGER NOT NULL PRIMARY KEY, "
                "name VARCHAR NOT NULL UNIQUE, leader VARCHAR NOT NULL UNIQUE, "
                "leader_made BOOLEAN, created_at DATETIME NOT NULL, stopped BOOLEAN)"
            )
        )
        await conn.execute(
            text(
                "INSERT INTO squads (id, name, leader, leader_made, created_at, "
                "stopped) VALUES (1, 'site', 'web:lead', 0, '2026-01-01', 0)"
            )
        )
    yield engine
    await engine.dispose()


async def test_init_schema_adds_squad_spend_and_limit_and_keeps_rows(
    legacy_squad_engine: AsyncEngine,
) -> None:
    await init_schema(legacy_squad_engine)
    async with legacy_squad_engine.begin() as conn:
        spend_cols = await conn.run_sync(_columns, "spend")
        squad_cols = await conn.run_sync(_columns, "squads")
        spend = (
            await conn.execute(text("SELECT thread_key, cost, squad FROM spend"))
        ).one()
        squad = (
            await conn.execute(
                text("SELECT name, stopped, limit_usd, origin FROM squads")
            )
        ).one()
    assert "squad" in spend_cols
    assert "limit_usd" in squad_cols
    assert tuple(spend) == ("web:t", 0.5, None)
    assert tuple(squad) == ("site", 0, None, None)


async def test_a_v0_25_0_peer_messages_table_gains_the_squad_key_and_keeps_its_mail(
    tmp_path: Path,
) -> None:
    engine = make_engine(tmp_path / "old.db")
    async with engine.begin() as conn:
        await conn.execute(
            text(
                "CREATE TABLE peer_messages (id VARCHAR NOT NULL PRIMARY KEY, "
                "sender VARCHAR NOT NULL, recipient VARCHAR NOT NULL, "
                "text VARCHAR NOT NULL, reply_to VARCHAR, "
                "sender_label VARCHAR NOT NULL, created_at FLOAT NOT NULL, "
                "delivered_at FLOAT)"
            )
        )
        await conn.execute(
            text(
                "INSERT INTO peer_messages VALUES "
                "('m-1', 'web:a', 'web:lead', 'hi', NULL, 'peer', 1.0, NULL)"
            )
        )
    await init_schema(engine)
    store = MessageStore(make_session_factory(engine))
    [mail] = await store.unread_mail("web:lead")
    assert (mail.text, mail.squad_key) == ("hi", None)
    await engine.dispose()
