"""Task rows: the board's tasks round-trip, and their mail is saved with them."""

from pathlib import Path

import pytest
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncEngine

from chief.persistence.db import init_schema, make_engine, make_session_factory
from chief.persistence.models import PeerMessageRow
from chief.persistence.squads import SquadStore
from chief.persistence.store import MessageStore
from chief.persistence.tasks import SquadTask, TaskNote, TaskStore

LEAD, A, B = "web:lead", "web:a", "web:b"


def mail(row_id: str, recipient: str = A) -> PeerMessageRow:
    return PeerMessageRow(
        id=row_id,
        sender=LEAD,
        recipient=recipient,
        text="[message m-1 from chief]\nbody\n[end message m-1]",
        sender_label="lead",
        created_at=1.0,
    )


@pytest.fixture
async def tasks(engine: AsyncEngine) -> TaskStore:
    factory = make_session_factory(engine)
    # A task is stored only for a squad there is: this one is id 1.
    await SquadStore(factory).insert("bare", "web:bare", made=False)
    return TaskStore(factory)


@pytest.fixture
def squads(engine: AsyncEngine) -> SquadStore:
    return SquadStore(make_session_factory(engine))


async def test_tasks_round_trip_by_number(tasks: TaskStore) -> None:
    first = SquadTask(2, "api", "the endpoint", "todo", "", (), (A, B))
    second = SquadTask(1, "db", "", "done", "schema in", (), (), True)
    await tasks.save(1, [first, second])
    assert await tasks.all(1) == [second, first]
    assert await tasks.all(2) == []


async def test_notes_round_trip(tasks: TaskStore) -> None:
    notes = (TaskNote(A, 1.5, "halfway"), TaskNote(None, 2.5, "use the new schema"))
    await tasks.save(1, [SquadTask(1, "db", notes=notes)])
    [task] = await tasks.all(1)
    assert task.notes == notes


async def test_a_v0_26_0_task_keeps_its_result_and_gains_notes(
    tmp_path: Path,
) -> None:
    engine = make_engine(tmp_path / "v0_26_0.db")
    await init_schema(engine)
    await SquadStore(make_session_factory(engine)).insert("site", LEAD, made=False)
    async with engine.begin() as conn:  # the squad stays, the task table goes back
        await conn.execute(text("DROP TABLE squad_tasks"))
        await conn.execute(text("PRAGMA user_version = 0"))
        await conn.execute(
            text(
                "CREATE TABLE squad_tasks (squad_id INTEGER NOT NULL, "
                "number INTEGER NOT NULL, name VARCHAR NOT NULL, "
                "description VARCHAR NOT NULL, status VARCHAR NOT NULL, "
                "result VARCHAR NOT NULL, depends_on JSON NOT NULL, "
                "assignees JSON NOT NULL, reminded BOOLEAN NOT NULL, "
                "branches JSON, PRIMARY KEY (squad_id, number))"
            )
        )
        await conn.execute(
            text(
                "INSERT INTO squad_tasks VALUES "
                "(1, 1, 'db', '', 'done', 'schema in', '[]', '[]', 0, NULL)"
            )
        )
    await init_schema(engine)
    tasks = TaskStore(make_session_factory(engine))
    old = SquadTask(1, "db", status="done", result="schema in")
    assert await tasks.all(1) == [old]
    noted = SquadTask(1, "db", "", "done", "schema in", notes=(TaskNote(A, 1.0, "x"),))
    await tasks.save(1, [noted])
    assert await tasks.all(1) == [noted]
    await engine.dispose()


async def test_saving_a_task_again_replaces_its_row(tasks: TaskStore) -> None:
    await tasks.save(1, [SquadTask(1, "db", status="todo", assignees=(A,))])
    await tasks.save(1, [SquadTask(1, "db", status="in_progress", assignees=(A,))])
    [task] = await tasks.all(1)
    assert task.status == "in_progress"


async def test_mail_is_saved_with_the_tasks(
    tasks: TaskStore, store: MessageStore
) -> None:
    await tasks.save(1, [SquadTask(1, "db")], [mail("m-a")])
    assert [row.id for row in await store.unread_mail(A)] == ["m-a"]
    assert len(await tasks.all(1)) == 1


async def test_a_task_and_its_mail_are_saved_together_or_not_at_all(
    tasks: TaskStore, store: MessageStore
) -> None:
    await store.ensure_session(A, "web")
    await store.save_mail(mail("m-taken"))
    with pytest.raises(IntegrityError):
        await tasks.save(1, [SquadTask(1, "db")], [mail("m-taken")])
    assert await tasks.all(1) == []


async def test_tasks_are_gone_with_their_squad(
    tasks: TaskStore, squads: SquadStore
) -> None:
    squad = await squads.insert("site", LEAD, False, (A, False))
    await tasks.save(squad.id, [SquadTask(1, "db")])
    await squads.delete(squad.id)
    assert await tasks.all(squad.id) == []


async def test_a_later_squad_sees_no_old_tasks(
    tasks: TaskStore, squads: SquadStore
) -> None:
    old = await squads.insert("site", LEAD, False, (A, False))
    await tasks.save(old.id, [SquadTask(1, "db")])
    await squads.remove(A)  # its last member: the squad goes with its board
    new = await squads.insert("shop", LEAD, False, (B, False))
    assert await tasks.all(new.id) == []


async def test_each_save_notifies_once_after_it_commits(engine: AsyncEngine) -> None:
    seen: list[int] = []
    factory = make_session_factory(engine)
    await SquadStore(factory).insert("site", LEAD, made=False)
    tasks = TaskStore(factory, lambda: seen.append(0))
    await tasks.save(1, [SquadTask(1, "db")], [mail("m-1")])
    assert seen == [0]


async def test_a_squad_store_passes_its_notice_to_its_tasks(
    engine: AsyncEngine,
) -> None:
    seen: list[int] = []
    factory = make_session_factory(engine)
    await SquadStore(factory).insert("site", LEAD, made=False)
    squads = SquadStore(factory, lambda: seen.append(0))
    await squads.tasks.save(1, [SquadTask(1, "db")])
    assert seen == [0]
