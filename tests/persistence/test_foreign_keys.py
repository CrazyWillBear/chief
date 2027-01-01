"""The database keeps a squad's rows from outliving it (or its post)."""

import pytest
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncEngine

from chief.persistence.board import BoardStore
from chief.persistence.db import make_session_factory
from chief.persistence.models import DirectRow, SquadPostRow, SquadWakeRow
from chief.persistence.squads import SquadStore
from chief.persistence.tasks import SquadTask, TaskStore

_SQUAD_TABLES = (
    "squad_members",
    "squad_tasks",
    "squad_posts",
    "squad_wakes",
    "squad_readers",
    "squad_direct_log",
)


async def _count(engine: AsyncEngine, table: str) -> int:
    async with engine.connect() as conn:
        return int(
            (await conn.execute(text(f"SELECT count(*) FROM {table}"))).scalar_one()
        )


async def test_foreign_keys_are_on_for_every_connection(engine: AsyncEngine) -> None:
    async with engine.connect() as one, engine.connect() as two:
        for conn in (one, two):
            assert (await conn.exec_driver_sql("PRAGMA foreign_keys")).scalar() == 1


async def test_a_write_for_a_squad_that_is_gone_fails_and_leaves_nothing(
    engine: AsyncEngine,
) -> None:
    factory = make_session_factory(engine)

    with pytest.raises(IntegrityError):
        await TaskStore(factory).save(99, [SquadTask(1, "db")])
    with pytest.raises(IntegrityError):
        await SquadStore(factory).add_member(99, "web:a", made=False)
    async with factory() as db:
        db.add(SquadWakeRow(post_id=99, thread_key="web:a", label="peer"))
        with pytest.raises(IntegrityError):
            await db.commit()

    for table in _SQUAD_TABLES:
        assert await _count(engine, table) == 0, table


async def test_deleting_a_squad_takes_all_its_rows(engine: AsyncEngine) -> None:
    factory = make_session_factory(engine)
    squads = SquadStore(factory)
    squad = await squads.insert("site", "web:lead", False, ("web:a", False))
    await squads.tasks.save(squad.id, [SquadTask(1, "db")])
    post = SquadPostRow(
        key="p-1", squad_id=squad.id, label="owner", text="hi", created_at=1.0
    )
    await BoardStore(factory).insert(post, {"web:a": "owner"})
    async with factory() as db:
        db.add(
            DirectRow(
                message_id="m",
                sender="web:a",
                recipients={"to": ["web:lead"]},
                text="t",
                created_at=1.0,
                squad_key=squad.key,
            )
        )
        await db.commit()
    for table in _SQUAD_TABLES:
        assert await _count(engine, table), table

    await squads.delete(squad.id)

    for table in ("squads", *_SQUAD_TABLES):
        assert await _count(engine, table) == 0, table
