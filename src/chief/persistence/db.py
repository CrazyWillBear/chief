"""Async SQLite engine setup.

NullPool is deliberate: a pooled sqlite fixture shares one connection (and so
one transaction) across concurrent sessions, which masked a real concurrency
bug (#134). Production and tests run the same engine configuration.
"""

import asyncio
import logging
from pathlib import Path
from typing import Any, Self

from sqlalchemy import Connection, inspect, text
from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)
from sqlalchemy.pool import NullPool

from chief.persistence.models import MODEL_VIEW_INDEX, Base

log = logging.getLogger(__name__)

SessionFactory = async_sessionmaker[AsyncSession]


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
    return create_async_engine(f"sqlite+aiosqlite:///{db_path}", poolclass=NullPool)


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
    """Add missing nullable columns to existing tables; return those it can't add."""
    # create_all never alters an existing table, so a model column added by a
    # newer release would be missing from an older database and crash every query
    # against that table. ADD COLUMN (no Alembic) lets it survive in place.
    inspector = inspect(conn)
    existing = set(inspector.get_table_names())
    stuck = []
    for table in Base.metadata.sorted_tables:
        if table.name not in existing:
            continue
        present = {col["name"] for col in inspector.get_columns(table.name)}
        for column in table.columns:
            if column.name in present:
                continue
            if not column.nullable:
                # Rows already there would have no value for it.
                stuck.append(f"{table.name}.{column.name}")
                continue
            coltype = column.type.compile(dialect=conn.dialect)
            conn.execute(
                text(f'ALTER TABLE "{table.name}" ADD COLUMN "{column.name}" {coltype}')
            )
            log.info("schema: added %s.%s (%s)", table.name, column.name, coltype)
    return stuck


async def init_schema(engine: AsyncEngine, *, on_trial: bool = False) -> None:
    """Create absent tables, add missing columns and the index on the model's rows.

    Args:
        engine: The engine to initialise the schema on.
        on_trial: Whether a failed boot goes back to the previous release.

    Raises:
        SchemaDrift: On trial, the database lacks a column that can't be added.
    """
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
        stuck = await conn.run_sync(_reconcile_columns)
        # create_all makes it only with a new table. Its columns are there by now.
        await conn.run_sync(MODEL_VIEW_INDEX.create, checkfirst=True)
    if not stuck:
        return
    drift = f"the database lacks NOT NULL columns: {', '.join(stuck)}"
    if on_trial:
        raise SchemaDrift(drift)
    # Nothing to go back to, so stopping would only take chief down.
    log.error("%s; reading those tables will fail", drift)
