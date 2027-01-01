"""Boot runs the database's missing upgrade steps, each whole or not at all."""

import logging
import os
import sqlite3
import stat
import time
from collections.abc import AsyncIterator, Callable
from contextlib import closing
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import Connection, event
from sqlalchemy.ext.asyncio import AsyncEngine

from chief.persistence import db, steps
from chief.persistence.db import (
    BASELINE,
    init_schema,
    make_engine,
    make_session_factory,
)
from chief.persistence.models import ScheduleRow
from chief.persistence.squads import SquadStore
from chief.persistence.state_dir import copy_database, upgrade_copy

#: A database from before versions that lacks tables and nullable columns only.
_BEFORE_VERSIONS = (
    "CREATE TABLE peer_messages (id VARCHAR PRIMARY KEY, sender VARCHAR, "
    "recipient VARCHAR, text VARCHAR, sender_label VARCHAR, created_at FLOAT)"
)


def _run(path: Path, script: str) -> None:
    with closing(sqlite3.connect(path)) as conn:
        conn.executescript(script)


def _ask(path: Path, query: str) -> list[tuple[Any, ...]]:
    with closing(sqlite3.connect(path)) as conn:
        return conn.execute(query).fetchall()


def _version(path: Path) -> int:
    return int(_ask(path, "PRAGMA user_version")[0][0])


def _tables(path: Path) -> set[str]:
    return {name for (name,) in _ask(path, "SELECT name FROM sqlite_master")}


def _sql(statement: str) -> Callable[[Connection], None]:
    def step(conn: Connection) -> None:
        conn.exec_driver_sql(statement)

    return step


@pytest.fixture
def path(tmp_path: Path) -> Path:
    return tmp_path / "chief.db"


@pytest.fixture
async def engine(path: Path) -> AsyncIterator[AsyncEngine]:
    engine = make_engine(path)
    yield engine
    await engine.dispose()


def _use(monkeypatch: pytest.MonkeyPatch, *made: Callable[[Connection], None]) -> None:
    """Have ``made`` be the steps, numbered from 2."""
    monkeypatch.setattr(steps, "STEPS", list(enumerate(made, start=2)))


async def _made_before_steps(engine: AsyncEngine, path: Path) -> None:
    """A database at the baseline, holding one chat's spend."""
    await init_schema(engine)
    _run(
        path,
        "INSERT INTO spend VALUES (1, 'web:t', 0.5, NULL, '2026-01-01');"
        "PRAGMA user_version = 1",
    )


async def test_a_new_database_takes_the_newest_version_and_runs_no_step(
    engine: AsyncEngine, path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _use(monkeypatch, _sql("this would fail"), _sql("so would this"))

    await init_schema(engine)

    assert _version(path) == 3
    assert "spend" in _tables(path)
    assert not upgrade_copy(path).exists()


async def test_a_database_from_before_versions_becomes_version_1(
    engine: AsyncEngine, path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _use(monkeypatch)
    _run(path, _BEFORE_VERSIONS)

    await init_schema(engine)

    assert _version(path) == 1
    assert "spend" in _tables(path)  # absent tables are made
    assert _ask(path, "SELECT squad_key FROM peer_messages") == []
    assert not upgrade_copy(path).exists()  # no step to run


async def test_boot_runs_only_the_missing_steps_in_order(
    engine: AsyncEngine, path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    await _made_before_steps(engine, path)
    first = _sql("ALTER TABLE spend RENAME COLUMN cost TO dollars")
    _use(monkeypatch, first)
    await init_schema(engine)
    assert _version(path) == 2

    _use(monkeypatch, first, _sql("ALTER TABLE spend RENAME COLUMN dollars TO usd"))
    await init_schema(engine)

    assert _version(path) == 3
    assert _ask(path, "SELECT usd FROM spend") == [(0.5,)]


async def test_a_step_that_fails_after_changing_things_leaves_nothing_changed(
    engine: AsyncEngine, path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    await _made_before_steps(engine, path)
    before = _ask(path, "SELECT * FROM sqlite_master ORDER BY name")

    def breaks(conn: Connection) -> None:
        conn.exec_driver_sql("CREATE TABLE half (n INTEGER)")
        conn.exec_driver_sql("ALTER TABLE spend ADD COLUMN half VARCHAR")
        conn.exec_driver_sql("DELETE FROM spend")
        conn.exec_driver_sql("DROP TABLE monitors")
        raise ValueError("halfway")

    _use(monkeypatch, breaks)

    with pytest.raises(ValueError, match="halfway"):
        await init_schema(engine)

    assert _ask(path, "SELECT * FROM sqlite_master ORDER BY name") == before
    assert _ask(path, "SELECT cost FROM spend") == [(0.5,)]
    assert _version(path) == 1


async def test_a_step_before_the_failing_one_does_not_stay(
    engine: AsyncEngine, path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    await _made_before_steps(engine, path)
    _use(monkeypatch, _sql("CREATE TABLE done (n INTEGER)"), _sql("not sql"))

    with pytest.raises(Exception, match="syntax error"):
        await init_schema(engine)

    assert "done" not in _tables(path)
    assert _version(path) == 1


async def test_a_failing_step_also_undoes_the_way_up_to_the_baseline(
    engine: AsyncEngine, path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _run(path, _BEFORE_VERSIONS)
    before = _ask(path, "SELECT * FROM sqlite_master ORDER BY name")
    _use(monkeypatch, _sql("not sql"))

    with pytest.raises(Exception, match="syntax error"):
        await init_schema(engine)

    assert _ask(path, "SELECT * FROM sqlite_master ORDER BY name") == before
    assert _version(path) == 0


async def test_a_step_that_leaves_a_row_pointing_at_nothing_changes_nothing(
    engine: AsyncEngine, path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    await _made_before_steps(engine, path)

    def orphans(conn: Connection) -> None:
        conn.exec_driver_sql("CREATE TABLE owners (id INTEGER PRIMARY KEY)")
        conn.exec_driver_sql("CREATE TABLE owned (o REFERENCES owners (id))")
        conn.exec_driver_sql("INSERT INTO owned VALUES (7)")

    _use(monkeypatch, orphans)

    with pytest.raises(RuntimeError, match="point at nothing"):
        await init_schema(engine)

    assert "owned" not in _tables(path)
    assert _version(path) == 1


async def test_a_copy_that_fails_leaves_no_half_made_files(
    path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _run(path, "CREATE TABLE t (n INTEGER)")
    copy = upgrade_copy(path)

    def full(partial: Path, _new: Path) -> None:
        for end in ("-journal", "-wal", "-shm"):
            Path(f"{partial}{end}").touch()
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(os, "replace", full)

    with pytest.raises(OSError, match="No space left"):
        copy_database(path, copy)

    assert list(path.parent.iterdir()) == [path]


async def test_foreign_keys_are_off_while_steps_run(
    engine: AsyncEngine, path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def keys_on(connection: Any, _record: object) -> None:
        connection.cursor().execute("PRAGMA foreign_keys=ON")

    event.listen(engine.sync_engine, "connect", keys_on)
    await _made_before_steps(engine, path)
    seen: list[int] = []

    def look(conn: Connection) -> None:
        seen.append(conn.exec_driver_sql("PRAGMA foreign_keys").scalar_one())

    _use(monkeypatch, look)

    await init_schema(engine)

    assert seen == [0]


async def test_a_database_newer_than_this_release_is_left_alone(
    engine: AsyncEngine, path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    await init_schema(engine)
    _run(path, "DROP TABLE spend; PRAGMA user_version = 9")

    await init_schema(engine, on_trial=True)

    assert "newer" in caplog.text
    assert "spend" not in _tables(path)
    assert _version(path) == 9


async def test_the_whole_database_is_saved_before_the_first_step(
    engine: AsyncEngine, path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    await _made_before_steps(engine, path)
    path.chmod(0o644)
    said: list[str] = []

    def told() -> None:
        assert upgrade_copy(path).exists()
        said.append("told")

    def drop(conn: Connection) -> None:
        said.append("step")
        conn.exec_driver_sql("DELETE FROM spend")

    _use(monkeypatch, drop)

    await init_schema(engine, before_steps=told)

    copy = upgrade_copy(path)
    assert said == ["told", "step"]
    assert copy.parent == path.parent
    assert stat.S_IMODE(copy.stat().st_mode) == 0o600
    assert _ask(copy, "SELECT cost FROM spend") == [(0.5,)]
    assert _version(copy) == 1


async def test_without_a_copy_no_step_runs(
    engine: AsyncEngine, path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    await _made_before_steps(engine, path)

    def full(*_: object, **__: object) -> None:
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(db, "copy_database", full)
    _use(monkeypatch, _sql("DELETE FROM spend"))

    with pytest.raises(RuntimeError, match="No space left.*no upgrade step was run"):
        await init_schema(
            engine, before_steps=lambda: pytest.fail("said the steps started")
        )

    assert _ask(path, "SELECT cost FROM spend") == [(0.5,)]
    assert _version(path) == 1


@pytest.mark.parametrize(("days", "kept"), [(6.9, True), (7.1, False)])
async def test_the_copy_goes_at_the_first_boot_a_week_after_it_was_made(
    engine: AsyncEngine, path: Path, days: float, kept: bool
) -> None:
    await init_schema(engine)
    copy = upgrade_copy(path)
    half = copy.with_name(f"{copy.name}-new")  # a boot died while making one
    copy.touch()
    half.touch()
    made = time.time() - days * 24 * 3600
    os.utime(copy, (made, made))

    await init_schema(engine)

    assert copy.exists() is kept
    assert not half.exists()


#: A version 1 database: squad 3 and its rows, what two gone squads left, two
#: schedules, mail and messages of a chat that is gone, and a legacy column.
_VERSION_1 = """
INSERT INTO squads VALUES
  (3, 'site', 'web:lead', 0, 0, NULL, NULL, NULL, NULL, NULL, NULL, 0, '2026-01-01');
INSERT INTO squad_members VALUES
  ('web:b', 3, 0, 0, NULL, '2026-01-01'),
  ('web:lost', 7, 0, 0, NULL, '2026-01-01'),
  ('web:a', 3, 1, 0, 1, '2026-01-02');
ALTER TABLE squad_members ADD COLUMN legacy VARCHAR;
INSERT INTO squad_tasks VALUES
  (3, 1, 'db', '', 'todo', '', '[]', '[]', 0, NULL, NULL),
  (7, 1, 'old', '', 'todo', '', '[]', '[]', 0, NULL, NULL);
INSERT INTO squad_posts VALUES
  (1, 'p-1', 3, NULL, 'owner', 'kept', 1.0),
  (2, 'p-2', 7, NULL, 'owner', 'gone', 1.0);
INSERT INTO squad_readers VALUES ('web:a', 3, 1), ('web:lost', 7, 2);
INSERT INTO squad_wakes VALUES
  (1, 'web:a', 'owner', NULL),
  (2, 'web:lost', 'owner', NULL),
  (99, 'web:lost', 'owner', NULL);
INSERT INTO schedules VALUES
  (1, 'one', '@every 60', 'web', 'web:a', 'p', NULL, 1, 0, NULL, NULL, '2026-01-01'),
  (5, 'five', '@every 60', 'web', 'web:a', 'p', NULL, 1, 0, NULL, NULL, '2026-01-01');
INSERT INTO finished_sessions VALUES
  ('web:done', '9@2026-01-01T00:00:00', 'gone', 'web:lead', 1.0);
INSERT INTO messages VALUES (1, 'web:lost', '{}', NULL, '2026-01-01');
INSERT INTO peer_messages (id, sender, recipient, text, sender_label, created_at)
  VALUES ('m', 'web:a', 'web:lost', 'secret words', 'peer', 1.0);
PRAGMA user_version = 1;
"""

_SQUAD_ROWS = {
    "squad_members": "SELECT thread_key, squad_id FROM squad_members ORDER BY rowid",
    "squad_tasks": "SELECT squad_id, name FROM squad_tasks",
    "squad_posts": "SELECT id, text FROM squad_posts",
    "squad_readers": "SELECT thread_key, squad_id FROM squad_readers",
    "squad_wakes": "SELECT post_id, thread_key FROM squad_wakes",
}


async def test_step_2_drops_what_gone_squads_left_and_no_id_comes_back(
    engine: AsyncEngine, path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    _run(path, BASELINE.read_text() + _VERSION_1)
    caplog.set_level(logging.INFO)

    await init_schema(engine, on_trial=True)

    assert _version(path) == 2
    assert {name: _ask(path, query) for name, query in _SQUAD_ROWS.items()} == {
        "squad_members": [("web:b", 3), ("web:a", 3)],
        "squad_tasks": [(3, "db")],
        "squad_posts": [(1, "kept")],
        "squad_readers": [("web:a", 3)],
        "squad_wakes": [(1, "web:a")],
    }
    assert _ask(path, "SELECT thread_key FROM messages") == [("web:lost",)]
    assert _ask(path, "SELECT id FROM peer_messages") == [("m",)]
    for said in (
        "deleted 1 rows of squad_members",
        "deleted 1 rows of squad_tasks",
        "deleted 1 rows of squad_posts",
        "deleted 1 rows of squad_readers",
        "deleted 2 rows of squad_wakes",
        "kept 1 rows of messages",
        "kept 1 rows of peer_messages",
    ):
        assert said in caplog.text
    assert "secret words" not in caplog.text

    copy = upgrade_copy(path)
    assert _version(copy) == 1
    assert len(_ask(copy, "SELECT * FROM squad_wakes")) == 3
    assert len(_ask(copy, "SELECT * FROM squad_members")) == 3

    factory = make_session_factory(engine)
    assert (await SquadStore(factory).insert("new", "web:x", made=False)).id == 10
    async with factory() as session:
        await session.delete(await session.get(ScheduleRow, 5))
        later = ScheduleRow(
            description="d", spec="@every 60", wake_channel="web", wake_thread="web:a"
        )
        session.add(later)
        await session.commit()
    assert later.id == 6
