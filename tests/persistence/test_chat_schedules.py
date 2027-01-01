"""A chat's delete ends the schedules that are its own, and nothing else."""

from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncEngine

from chief.persistence.chat_schedules import SchedulesChangedError
from chief.persistence.db import make_session_factory
from chief.persistence.models import MessageRow, ScheduleRow, SessionRow
from chief.persistence.store import MessageStore

OLD = datetime(2026, 1, 1, tzinfo=UTC)
NEW = OLD + timedelta(days=1)


async def chat(engine: AsyncEngine, key: str, created: datetime) -> None:
    async with make_session_factory(engine)() as db:
        db.add(
            SessionRow(
                thread_key=key,
                channel="web",
                read_to=OLD,
                created_at=created,
            )
        )
        await db.commit()


async def schedule(
    engine: AsyncEngine,
    *,
    wake: str,
    created: datetime,
    command: str | None = None,
    made_by: str | None = None,
) -> int:
    async with make_session_factory(engine)() as db:
        row = ScheduleRow(
            description="d",
            spec="@every 60",
            wake_channel="web",
            wake_thread=wake,
            prompt="" if command else "p",
            command=command,
            made_by=made_by,
            created_at=created,
        )
        db.add(row)
        await db.commit()
        return row.id


async def remaining(engine: AsyncEngine) -> list[int]:
    async with make_session_factory(engine)() as db:
        return list(await db.scalars(select(ScheduleRow.id).order_by(ScheduleRow.id)))


async def identity(engine: AsyncEngine, schedule_id: int) -> str:
    """The schedule's id as a delete is shown it, or a stand-in once it is gone."""
    async with make_session_factory(engine)() as db:
        row = await db.get(ScheduleRow, schedule_id)
        return str(row.id) if row else f"{schedule_id} gone"


async def made_by_of(engine: AsyncEngine, schedule_id: int) -> str | None:
    async with make_session_factory(engine)() as db:
        row = await db.get(ScheduleRow, schedule_id)
        assert row is not None
        return row.made_by


async def test_a_delete_ends_the_wake_and_command_rows_of_that_chat_only(
    engine: AsyncEngine, store: MessageStore
) -> None:
    await chat(engine, "web:a", OLD)
    await chat(engine, "web:b", OLD)
    wake_a = await schedule(engine, wake="web:a", created=NEW)
    command_a = await schedule(engine, wake="web:a", created=NEW, command="ls")
    other = await schedule(engine, wake="web:b", created=NEW)

    ended = await store.delete_session("web:a")

    assert [row.id for row in ended] == [wake_a, command_a]
    assert await remaining(engine) == [other]


@pytest.mark.parametrize("shown", [[], [1], [1, 2, 3], [2, 9]])
async def test_a_delete_is_refused_whole_when_other_schedules_were_shown(
    engine: AsyncEngine, store: MessageStore, shown: list[int]
) -> None:
    await chat(engine, "web:a", OLD)
    rows = [
        await schedule(engine, wake="web:a", created=NEW, made_by="web:a"),
        await schedule(engine, wake="web:a", created=NEW, command="ls"),
    ]
    assert rows == [1, 2]

    with pytest.raises(SchedulesChangedError):
        await store.delete_session(
            "web:a", shown=[await identity(engine, row) for row in shown]
        )

    assert await store.channel("web:a") == "web"
    assert await remaining(engine) == rows
    assert await made_by_of(engine, rows[0]) == "web:a"


async def test_a_delete_goes_ahead_when_the_shown_schedules_are_still_the_ones(
    engine: AsyncEngine, store: MessageStore
) -> None:
    await chat(engine, "web:a", OLD)
    wake = await schedule(engine, wake="web:a", created=NEW)
    command = await schedule(engine, wake="web:a", created=NEW, command="ls")

    shown = [await identity(engine, wake), await identity(engine, command)]

    await store.delete_session("web:a", keep_commands=True, shown=shown)

    assert await remaining(engine) == [command]
    # Gone already: another page deleted it, so there is nothing left to refuse.
    assert await store.delete_session("web:a", shown=shown) == []


async def test_a_command_made_under_an_earlier_chat_of_the_name_stays(
    engine: AsyncEngine, store: MessageStore
) -> None:
    earlier = await schedule(engine, wake="web:a", created=OLD, command="ls")
    await chat(engine, "web:a", NEW)

    assert await store.delete_session("web:a") == []

    assert await remaining(engine) == [earlier]


async def test_a_nonexistent_chat_ends_nothing(
    engine: AsyncEngine, store: MessageStore
) -> None:
    ghost = await schedule(engine, wake="web:ghost", created=NEW)

    assert await store.delete_session("web:ghost") == []

    assert await remaining(engine) == [ghost]


async def test_a_delete_clears_the_maker_of_schedules_the_chat_made(
    engine: AsyncEngine, store: MessageStore
) -> None:
    await chat(engine, "web:a", OLD)
    await chat(engine, "web:b", OLD)
    made = await schedule(engine, wake="web:b", created=NEW, made_by="web:a")

    await store.delete_session("web:a")

    assert await remaining(engine) == [made]
    assert await made_by_of(engine, made) is None


async def test_a_clear_keeps_every_schedule(
    engine: AsyncEngine, store: MessageStore
) -> None:
    await chat(engine, "web:a", OLD)
    kept = [
        await schedule(engine, wake="web:a", created=NEW),
        await schedule(engine, wake="web:a", created=NEW, command="ls"),
    ]

    await store.clear("web:a")

    assert await remaining(engine) == kept


async def test_schedules_of_lists_what_a_delete_would_end(
    engine: AsyncEngine, store: MessageStore
) -> None:
    await chat(engine, "web:a", OLD)
    wake = await schedule(engine, wake="web:a", created=NEW)
    await schedule(engine, wake="web:ghost", created=NEW)

    assert [row.id for row in await store.schedules_of("web:a")] == [wake]
    assert await store.schedules_of("web:ghost") == []


async def test_an_empty_command_is_a_wake_however_it_was_stored(
    engine: AsyncEngine, store: MessageStore
) -> None:
    await chat(engine, "web:a", OLD)
    # Made before its chat, so only a wake, not a command of it, can be its own.
    wake = await schedule(
        engine, wake="web:a", created=OLD - timedelta(days=1), command=""
    )

    assert [row.id for row in await store.schedules_of("web:a")] == [wake]
    assert await store.left_behind() == []


async def test_left_behind_lists_the_schedules_whose_chat_is_gone(
    engine: AsyncEngine, store: MessageStore
) -> None:
    await chat(engine, "web:a", OLD)
    await schedule(engine, wake="web:a", created=NEW)
    await schedule(engine, wake="web:a", created=NEW, command="ls")
    ghost = await schedule(engine, wake="web:ghost", created=NEW)
    ghost_command = await schedule(engine, wake="web:ghost", created=NEW, command="ls")
    # A command made under an earlier chat of the same name: its chat is gone.
    older = await schedule(
        engine, wake="web:a", created=OLD - timedelta(days=1), command="ls"
    )

    assert [row.id for row in await store.left_behind()] == [
        ghost,
        ghost_command,
        older,
    ]
    assert await remaining(engine) == [1, 2, ghost, ghost_command, older]


async def test_a_delete_of_a_shortened_chat_leaves_no_older_messages(
    engine: AsyncEngine, store: MessageStore
) -> None:
    await chat(engine, "web:a", OLD)
    old = [{"role": "user", "content": str(n)} for n in range(4)]
    await store.append("web:a", old)
    summary = {"role": "user", "content": "summary"}
    await store.shorten("web:a", [summary, *old[2:]], tail=2)
    assert (await store.shown("web:a")).older
    wake = await schedule(engine, wake="web:a", created=NEW)
    command = await schedule(engine, wake="web:a", created=NEW, command="ls")

    ended = await store.delete_session("web:a")

    assert [row.id for row in ended] == [wake, command]
    assert await remaining(engine) == []
    async with make_session_factory(engine)() as db:
        assert list(await db.scalars(select(MessageRow.id))) == []


async def test_keeping_commands_ends_only_the_wakes(
    engine: AsyncEngine, store: MessageStore
) -> None:
    await chat(engine, "web:a", OLD)
    wake = await schedule(engine, wake="web:a", created=NEW)
    command = await schedule(engine, wake="web:a", created=NEW, command="ls")

    ended = await store.delete_session("web:a", keep_commands=True)

    assert [row.id for row in ended] == [wake]
    assert await remaining(engine) == [command]


async def test_a_kept_command_is_not_left_behind_but_an_older_one_still_is(
    engine: AsyncEngine, store: MessageStore
) -> None:
    await chat(engine, "web:a", OLD)
    await schedule(engine, wake="web:a", created=NEW, command="ls")
    older = await schedule(
        engine, wake="web:a", created=OLD - timedelta(days=1), command="ls"
    )

    await store.delete_session("web:a", keep_commands=True)

    assert [row.id for row in await store.left_behind()] == [older]
