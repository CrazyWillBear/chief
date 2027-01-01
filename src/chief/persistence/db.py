"""Async SQLite engine setup.

NullPool is deliberate: a pooled sqlite fixture shares one connection (and so
one transaction) across concurrent sessions, which masked a real concurrency
bug (#134). Production and tests run the same engine configuration.
"""

import asyncio
import logging
import sqlite3
import time
from collections.abc import Callable
from contextlib import closing
from pathlib import Path
from typing import Any, Self

from sqlalchemy import Connection, event, inspect, text
from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)
from sqlalchemy.pool import NullPool

from chief.persistence import steps
from chief.persistence.models import MODEL_VIEW_INDEX, Base
from chief.persistence.state_dir import copy_database, upgrade_copy

log = logging.getLogger(__name__)

SessionFactory = async_sessionmaker[AsyncSession]

#: The schema of version 1, which a database from before versions is brought up to.
BASELINE = Path(__file__).with_name("baseline.sql")
#: An upgrade's copy goes after this, so deleted chats don't live on in it.
_COPY_KEPT_SECONDS = 7 * 24 * 3600.0


class SchemaDrift(RuntimeError):
    """The database lacks columns this release needs and cannot add."""


def make_engine(db_path: Path) -> AsyncEngine:
    """Create the async sqlite engine for a database file.

    Args:
        db_path: The database file; its parent directory is created.

    Returns:
        The engine.
    """
    db_path.parent.mkdir(parents=True, exist_ok=True)
    engine = create_async_engine(f"sqlite+aiosqlite:///{db_path}", poolclass=NullPool)
    event.listen(engine.sync_engine, "connect", _foreign_keys_on)
    return engine


def _foreign_keys_on(connection: Any, _record: object) -> None:
    """Have a new connection enforce the foreign keys, which sqlite leaves off."""
    cursor = connection.cursor()
    cursor.execute("PRAGMA foreign_keys = ON")
    cursor.close()


# The tasks inside a session, counted: nested sessions in one task add up.
_inside: dict[asyncio.Task[Any], int] = {}


def in_database(task: asyncio.Task[Any]) -> bool:
    """Whether ``task`` is inside a session, so a database call may be running.

    Args:
        task: The task to check.

    Returns:
        True from a session's ``__aenter__`` until its ``__aexit__`` returns.
    """
    return task in _inside


class _TrackedSession(AsyncSession):
    """An AsyncSession that notes the task inside it, for ``in_database``."""

    _task: asyncio.Task[Any] | None = None

    async def __aenter__(self) -> Self:
        task = asyncio.current_task()
        assert task is not None  # a session is always opened inside a task
        _inside[task] = _inside.get(task, 0) + 1
        self._task = task
        try:
            return await super().__aenter__()
        except BaseException:
            _leave(task)
            raise

    async def __aexit__(self, *exc: object) -> None:
        try:
            await super().__aexit__(*exc)
        finally:
            if self._task is not None:
                _leave(self._task)


def _leave(task: asyncio.Task[Any]) -> None:
    if _inside[task] == 1:
        del _inside[task]
    else:
        _inside[task] -= 1


def make_session_factory(engine: AsyncEngine) -> SessionFactory:
    """Build a session factory bound to an engine.

    Args:
        engine: The engine sessions run on.

    Returns:
        A factory whose sessions keep their objects after commit
        (``expire_on_commit`` off, as asyncio needs).
    """
    return async_sessionmaker(engine, class_=_TrackedSession, expire_on_commit=False)


def _reconcile_columns(conn: Connection) -> list[str]:
    """Bring a database from before versions to the baseline; return what can't be."""
    # Against the baseline, never the models: a later step must find a column as
    # it was, not as the newest release has it.
    inspector = inspect(conn)
    existing = set(inspector.get_table_names())
    stuck = []
    with closing(sqlite3.connect(":memory:")) as baseline:
        baseline.executescript(BASELINE.read_text())
        # Tables before their indexes.
        made = baseline.execute(
            "SELECT type, name, tbl_name, sql FROM sqlite_master "
            "WHERE sql IS NOT NULL AND name NOT LIKE 'sqlite_%' ORDER BY type DESC"
        ).fetchall()
        for kind, name, table, sql in made:
            if table not in existing:
                conn.exec_driver_sql(sql)
                continue
            if kind != "table":
                continue
            present = {col["name"] for col in inspector.get_columns(name)}
            columns = baseline.execute(f'PRAGMA table_info("{name}")')
            for _, column, coltype, not_null, _, _ in columns:
                if column in present:
                    continue
                if not_null:
                    # Rows already there would have no value for it.
                    stuck.append(f"{name}.{column}")
                    continue
                conn.execute(
                    text(f'ALTER TABLE "{name}" ADD COLUMN "{column}" {coltype}')
                )
                log.info("schema: added %s.%s (%s)", name, column, coltype)
    return stuck


def _drop_old_copy(database: Path) -> None:
    """Delete an upgrade's copy once it is old, and any half-made one."""
    copy = upgrade_copy(database)
    for path in database.parent.glob(f"{copy.name}*"):
        if path != copy or time.time() - path.stat().st_mtime >= _COPY_KEPT_SECONDS:
            path.unlink()


def _save_copy(database: Path) -> None:
    try:
        copy_database(database, upgrade_copy(database), mode=0o600)
    except (OSError, sqlite3.Error) as exc:
        raise RuntimeError(
            f"could not save a copy of the database before upgrading it ({exc}), "
            "so no upgrade step was run"
        ) from exc


def _upgrade(
    conn: Connection,
    database: Path,
    on_trial: bool,
    before_steps: Callable[[], None],
) -> None:
    """Take the database to the newest version in one go, or leave it as it was."""
    version = conn.exec_driver_sql("PRAGMA user_version").scalar_one()
    latest = steps.STEPS[-1][0] if steps.STEPS else 1
    if version > latest:
        log.error(
            "the database is at version %s, newer than this release knows (%s); "
            "leaving it as it is",
            version,
            latest,
        )
        return
    new = version == 0 and not inspect(conn).get_table_names()
    missing = [] if new else [step for number, step in steps.STEPS if number > version]
    if missing:
        _save_copy(database)
        before_steps()
    # Steps may rebuild tables. Outside a transaction, or sqlite ignores it.
    conn.exec_driver_sql("PRAGMA foreign_keys = OFF")
    conn.commit()
    stuck: list[str] = []
    # One transaction: a database half upgraded would be copied over the only
    # original by the next boot.
    with conn.begin():
        # The driver opens none before a schema change by itself.
        conn.exec_driver_sql("BEGIN IMMEDIATE")
        if version == 0 and not new:
            stuck = _reconcile_columns(conn)
        if stuck:
            drift = f"the database lacks NOT NULL columns: {', '.join(stuck)}"
            if on_trial or missing:
                raise SchemaDrift(drift)
            # Nothing to go back to, so stopping would only take chief down.
            log.error("%s; reading those tables will fail", drift)
        for step in missing:
            step(conn)
        Base.metadata.create_all(conn)
        # create_all makes it only with a new table. Its columns are there by now.
        MODEL_VIEW_INDEX.create(conn, checkfirst=True)
        if missing and conn.exec_driver_sql("PRAGMA foreign_key_check").first():
            raise RuntimeError("an upgrade step left rows that point at nothing")
        if not stuck:
            conn.exec_driver_sql(f"PRAGMA user_version = {int(latest)}")
    if missing:
        log.info("schema: the database is now at version %s", latest)


async def init_schema(
    engine: AsyncEngine,
    *,
    on_trial: bool = False,
    before_steps: Callable[[], None] = lambda: None,
) -> None:
    """Make a new database, or run the upgrade steps an existing one lacks.

    A copy of the database is saved beside it before its first missing step, and
    deleted by the first call a week or more later.

    Args:
        engine: The engine of the database file.
        on_trial: Whether a failed boot goes back to the previous release.
        before_steps: Called once the copy is saved, before any step runs.

    Raises:
        SchemaDrift: The database lacks a column that can't be added, and this is a
            trial or a step is waiting.
        RuntimeError: The copy could not be saved.
    """
    database = Path(str(engine.url.database))
    _drop_old_copy(database)
    async with engine.connect() as conn:
        await conn.run_sync(_upgrade, database, on_trial, before_steps)
