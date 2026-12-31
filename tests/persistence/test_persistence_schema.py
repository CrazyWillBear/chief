"""Schema-init reconciles additive columns on an existing database.

``create_all`` only creates absent tables; it never alters an existing one. An
in-place update that adds a column to a model would then be missing
from a database created before the change and crash every query against it
(the mini's ``schedules.command`` crash, 2026-07-20). ``init_schema`` must add
back the safe (nullable) columns so an additive change survives without a reset.
"""

import importlib
import subprocess
import sys
from collections.abc import AsyncIterator
from datetime import UTC, datetime
from pathlib import Path

import pytest
from sqlalchemy import (
    Connection,
    MetaData,
    UniqueConstraint,
    insert,
    inspect,
    text,
)
from sqlalchemy.ext.asyncio import AsyncEngine

from chief.home import code_dir
from chief.persistence.db import (
    SchemaDrift,
    init_schema,
    make_engine,
    make_session_factory,
)
from chief.persistence.models import Base
from chief.persistence.sidebar import SidebarOrder
from chief.persistence.squads import SquadStore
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
    assert "permission_groups" in squad_cols
    assert tuple(spend) == ("web:t", 0.5, None)
    assert tuple(squad) == ("site", 0, None, None)


async def test_an_older_squad_keeps_its_members_and_nothing_is_arranged(
    tmp_path: Path,
) -> None:
    engine = make_engine(tmp_path / "old.db")
    await init_schema(engine)
    factory = make_session_factory(engine)
    squad = await SquadStore(factory).insert("site", "web:lead", made=False)
    for thread in ("web:b", "web:a"):
        await SquadStore(factory).add_member(squad.id, thread, made=False)
    async with engine.begin() as conn:  # as the release before left it
        await conn.execute(text("ALTER TABLE squad_members DROP COLUMN place"))
        await conn.execute(text("DROP TABLE sidebar_places"))

    await init_schema(engine)
    [stored] = await SquadStore(factory).all()
    assert list(stored.members) == ["web:b", "web:a"]
    assert await SidebarOrder(factory).read() == []
    await engine.dispose()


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


async def _peer_messages_without_text(tmp_path: Path) -> AsyncEngine:
    """An engine whose ``peer_messages`` lacks a column no ALTER can add."""
    engine = make_engine(tmp_path / "old.db")
    async with engine.begin() as conn:
        await conn.execute(text("CREATE TABLE peer_messages (id VARCHAR PRIMARY KEY)"))
    return engine


async def test_a_release_on_trial_stops_on_a_column_it_cannot_add(
    tmp_path: Path,
) -> None:
    engine = await _peer_messages_without_text(tmp_path)
    with pytest.raises(SchemaDrift, match=r"peer_messages\.text"):
        await init_schema(engine, on_trial=True)
    await engine.dispose()


async def test_an_accepted_release_still_boots_on_a_column_it_cannot_add(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """There is no older release to go back to, so a stop would only be an outage."""
    engine = await _peer_messages_without_text(tmp_path)
    await init_schema(engine)
    assert "peer_messages.text" in caplog.text
    async with engine.begin() as conn:
        assert "squad_key" in await conn.run_sync(_columns, "peer_messages")
    await engine.dispose()


def _released_metadata(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> MetaData:
    """The tables as the newest release behind this commit declares them."""

    def git(*args: str) -> str:
        done = subprocess.run(
            ("git", *args), cwd=code_dir(), capture_output=True, text=True
        )
        if done.returncode:
            pytest.fail(
                "needs a full clone with the release tags (git fetch --tags "
                f"--unshallow): {done.stderr.strip()}"
            )
        return done.stdout

    tag = git("describe", "--tags", "--abbrev=0", "--match", "v*").strip()
    source = tmp_path / "released_models.py"
    source.write_text(git("show", f"{tag}:src/chief/persistence/models.py"))
    monkeypatch.syspath_prepend(tmp_path)
    monkeypatch.delitem(sys.modules, source.stem, raising=False)
    metadata = importlib.import_module(source.stem).Base.metadata
    assert isinstance(metadata, MetaData)
    return metadata


#: Tables and ``table.column`` names removed on purpose since the last release.
DROPPED: set[str] = set()


def _broken(conn: Connection) -> list[str]:
    """What the current models cannot use in an upgraded database."""
    database = inspect(conn)
    broken = []
    for table in database.get_table_names():
        model = Base.metadata.tables.get(table)
        if model is None:
            broken += [table] if table not in DROPPED else []
            continue
        for column in database.get_columns(table):
            name = f"{table}.{column['name']}"
            mapped = model.columns.get(column["name"])
            if mapped is None:
                # Left in place, a required one fails every insert.
                if name not in DROPPED or not column["nullable"]:
                    broken.append(name)
            elif str(mapped.type.compile(conn.dialect)) != str(column["type"]) or (
                mapped.nullable and not column["nullable"]
            ):
                broken.append(name)
        # Boot adds no unique rule, and only the one index it names.
        indexes = {index["name"] for index in database.get_indexes(table)}
        broken += [str(i.name) for i in model.indexes if i.name not in indexes]
        rules = [set(r["column_names"]) for r in database.get_unique_constraints(table)]
        broken += [
            f"{table} unique {sorted(rule.columns.keys())}"
            for rule in model.constraints
            if isinstance(rule, UniqueConstraint)
            and set(rule.columns.keys()) not in rules
        ]
    return broken


async def test_a_database_from_the_last_release_works_with_these_models(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """If this fails: new columns must be nullable, old ones and tables stay as is.

    List one removed on purpose in ``DROPPED``.
    """
    released = _released_metadata(tmp_path, monkeypatch)
    engine = make_engine(tmp_path / "released.db")
    async with engine.begin() as conn:
        await conn.run_sync(released.create_all)
    await init_schema(engine, on_trial=True)
    async with engine.begin() as conn:
        assert await conn.run_sync(_broken) == []
    await engine.dispose()


async def test_the_last_release_still_works_on_a_database_from_these_models(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A failed update goes back to it, and it finds the newer indexes there."""
    engine = make_engine(tmp_path / "newer.db")
    await init_schema(engine)
    released = _released_metadata(tmp_path, monkeypatch)
    said = {"role": "user", "content": "hi"}
    async with engine.begin() as conn:
        await conn.run_sync(released.create_all)
        await conn.execute(
            insert(released.tables["messages"]).values(
                thread_key="cli:t", message=said, created_at=datetime.now(UTC)
            )
        )
        indexes = await conn.run_sync(lambda c: inspect(c).get_indexes("messages"))
    assert "ix_messages_model_view" in {index["name"] for index in indexes}
    await init_schema(engine)
    store = MessageStore(make_session_factory(engine))
    assert await store.load("cli:t") == [said]
    await engine.dispose()


@pytest.mark.parametrize(
    ("statement", "broken"),
    [
        pytest.param(
            "ALTER TABLE peer_messages RENAME reply_to TO old_name",
            "peer_messages.old_name",
            id="renamed column",
        ),
        pytest.param("ALTER TABLE spend RENAME TO costs", "costs", id="renamed table"),
        pytest.param(
            "ALTER TABLE spend DROP COLUMN cost; ALTER TABLE spend ADD cost VARCHAR",
            "spend.cost",
            id="new type",
        ),
        pytest.param(
            "ALTER TABLE spend DROP COLUMN squad; "
            "ALTER TABLE spend ADD squad VARCHAR NOT NULL DEFAULT ''",
            "spend.squad",
            id="now optional",
        ),
        pytest.param(
            "DROP INDEX ix_peer_messages_recipient",
            "ix_peer_messages_recipient",
            id="new index",
        ),
        pytest.param(
            "DROP TABLE squads; CREATE TABLE squads (name VARCHAR NOT NULL)",
            "squads unique ['name']",
            id="new unique rule",
        ),
    ],
)
async def test_the_release_check_sees_what_the_models_cannot_use(
    tmp_path: Path, statement: str, broken: str
) -> None:
    engine = make_engine(tmp_path / "old.db")
    await init_schema(engine)
    async with engine.begin() as conn:
        assert await conn.run_sync(_broken) == []
        for step in statement.split("; "):
            await conn.execute(text(step))
        assert broken in await conn.run_sync(_broken)
    await engine.dispose()
