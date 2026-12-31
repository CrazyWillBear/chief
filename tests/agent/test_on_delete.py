"""A delete tells its listeners; a clear does not, the chat is still there."""

from datetime import UTC, datetime

import pytest
from sqlalchemy.ext.asyncio import AsyncEngine

from chief.agent.squad_link import DeleteRefusedError
from chief.agent.wipe import ShieldedError
from chief.persistence.models import ScheduleRow
from chief.persistence.store import MessageStore
from tests.agent.test_session_tools import make_registry
from tests.persistence.test_chat_schedules import identity, remaining, schedule


async def test_a_delete_calls_the_delete_listeners_and_a_clear_does_not(
    store: MessageStore,
) -> None:
    _, manager = make_registry(store)
    deleted: list[str] = []
    manager.set_on_delete(deleted.append)
    await manager.get_or_create("web:a", "web")

    assert await manager.clear("web:a")
    assert deleted == []

    assert await manager.delete("web:a")
    assert deleted == ["web:a"]


async def test_each_new_chat_is_announced_once_also_when_made_again(
    store: MessageStore,
) -> None:
    _, manager = make_registry(store)
    made: list[str] = []
    manager.set_on_new(made.append)
    await manager.get_or_create("web:a", "web")
    await manager.create("web:a", "web")
    await manager.create("web:b", "web")
    assert made == ["web:a", "web:b"]
    assert await manager.delete("web:a")
    await manager.get_or_create("web:a", "web")
    assert made == ["web:a", "web:b", "web:a"]


async def test_a_delete_hands_the_schedules_it_ended_to_the_listeners(
    engine: AsyncEngine, store: MessageStore
) -> None:
    _, manager = make_registry(store)
    ended: list[tuple[str, list[int]]] = []

    async def listen(thread_key: str, rows: list[ScheduleRow]) -> None:
        ended.append((thread_key, [row.id for row in rows]))

    manager.set_on_schedules_ended(listen)
    await manager.get_or_create("web:a", "web")
    wake = await schedule(engine, wake="web:a", created=datetime.now(UTC))

    assert await manager.clear("web:a")
    assert ended == []

    assert await manager.delete("web:a")
    assert ended == [("web:a", [wake])]


async def test_a_refused_delete_ends_no_schedules(
    engine: AsyncEngine, store: MessageStore
) -> None:
    _, manager = make_registry(store)
    ended: list[str] = []

    async def listen(thread_key: str, rows: list[ScheduleRow]) -> None:
        ended.append(thread_key)

    manager.set_on_schedules_ended(listen)
    await manager.get_or_create("web:main", "web")
    session = await manager.get_or_create("web:a", "web")
    wake = await schedule(engine, wake="web:a", created=datetime.now(UTC))

    with pytest.raises(DeleteRefusedError):
        await manager.delete("web:main")

    await manager.set_shielded("web:a", True)
    with pytest.raises(ShieldedError):
        await manager.delete("web:a")
    await manager.set_shielded("web:a", False)

    await session.lock.acquire()  # a turn is in progress
    try:
        assert not await manager.delete("web:a")
    finally:
        session.lock.release()

    assert ended == []
    assert await remaining(engine) == [wake]


async def test_the_ending_note_names_what_a_delete_would_end(
    engine: AsyncEngine, store: MessageStore
) -> None:
    _, manager = make_registry(store)
    for key in ("web:main", "web:a", "web:b", "web:c", "web:d"):
        await manager.get_or_create(key, "web")
    await manager.set_shielded("web:c", True)
    now = datetime.now(UTC)
    wake_a = await schedule(engine, wake="web:a", created=now)
    wake_b = await schedule(engine, wake="web:b", created=now)
    await schedule(engine, wake="web:main", created=now)
    await schedule(engine, wake="web:c", created=now)

    assert (await manager.ending_note(["web:a"])).text == (
        f"web:a's schedules end with it:\n#{wake_a} [@every 60] d -> wakes web:a"
    )
    assert (await manager.ending_note(["web:a", "web:b"])).text == (
        f"web:a's schedules end with it:\n#{wake_a} [@every 60] d -> wakes web:a\n"
        f"web:b's schedules end with it:\n#{wake_b} [@every 60] d -> wakes web:b"
    )
    assert (await manager.ending_note(["web:main", "web:c", "web:d"])).text == ""


async def test_keeping_commands_hands_the_listeners_only_the_wakes(
    engine: AsyncEngine, store: MessageStore
) -> None:
    _, manager = make_registry(store)
    heard: list[int] = []

    async def listen(thread_key: str, rows: list[ScheduleRow]) -> None:
        heard.extend(row.id for row in rows)

    manager.set_on_schedules_ended(listen)
    await manager.get_or_create("web:a", "web")
    now = datetime.now(UTC)
    wake = await schedule(engine, wake="web:a", created=now)
    command = await schedule(engine, wake="web:a", created=now, command="ls")

    ended: list[ScheduleRow] = []
    assert await manager.delete("web:a", keep_commands=True, ended=ended)

    assert [row.id for row in ended] == [wake]
    assert heard == [wake]
    assert await remaining(engine) == [command]


async def test_a_stored_empty_command_is_named_with_the_wakes(
    engine: AsyncEngine, store: MessageStore
) -> None:
    _, manager = make_registry(store)
    await manager.get_or_create("web:a", "web")
    wake = await schedule(engine, wake="web:a", created=datetime.now(UTC), command="")

    assert await manager.schedule_notes(["web:a"]) == (
        f"web:a's schedules end with it:\n#{wake} [@every 60] d -> wakes web:a",
        "",
        {"web:a": [await identity(engine, wake)]},
    )


async def test_the_ending_note_names_commands_as_ending_or_staying(
    engine: AsyncEngine, store: MessageStore
) -> None:
    _, manager = make_registry(store)
    await manager.get_or_create("web:a", "web")
    command = await schedule(
        engine, wake="web:a", created=datetime.now(UTC), command="ls"
    )

    assert (await manager.ending_note(["web:a"])).text == (
        f"web:a's scheduled commands end with it:\n"
        f"#{command} [@every 60] d -> runs `ls`"
    )
    assert (await manager.ending_note(["web:a"], keep_commands=True)).text == (
        f"web:a's scheduled commands stay:\n#{command} [@every 60] d -> runs `ls`"
    )
    assert await manager.schedule_notes(["web:a"]) == (
        "",
        f"web:a's scheduled commands:\n#{command} [@every 60] d -> runs `ls`",
        {"web:a": [await identity(engine, command)]},
    )
