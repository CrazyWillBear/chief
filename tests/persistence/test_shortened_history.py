"""A shortened chat keeps its folded rows for the page, out of the model's view."""

from typing import Any

import pytest
from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import AsyncEngine

from chief.agent.compaction_keep import NOTE_PREFIX
from chief.persistence.db import SessionFactory, init_schema, make_session_factory
from chief.persistence.models import MessageRow
from chief.persistence.store import MessageStore


@pytest.fixture
def factory(engine: AsyncEngine) -> SessionFactory:
    return make_session_factory(engine)


def msg(index: int) -> dict[str, Any]:
    return {"role": "user", "content": f"m{index}"}


def note(text: str) -> dict[str, Any]:
    return {"role": "system", "content": NOTE_PREFIX + text}


async def seed(store: MessageStore, thread: str, count: int) -> list[dict[str, Any]]:
    messages = [msg(index) for index in range(count)]
    for message in messages:
        await store.append(thread, [message])
    return messages


async def page_view(
    store: MessageStore, thread: str, size: int = 100
) -> list[dict[str, Any]]:
    """Walk the page from its shown rows back through every older step."""
    shown = await store.shown(thread)
    older: list[dict[str, Any]] = []
    before = shown.first_id
    while before is not None:
        step = await store.shown_before(thread, before, size=size)
        older = [*step.messages, *older]
        before = step.first_id if step.older else None
    return [*older, *shown.messages]


async def row_count(factory: SessionFactory) -> int:
    async with factory() as db:
        return await db.scalar(select(func.count()).select_from(MessageRow)) or 0


async def test_a_shortening_keeps_folded_rows_for_the_page_only(
    store: MessageStore,
) -> None:
    old = await seed(store, "cli:t", 4)
    summary = note("first")

    await store.shorten("cli:t", [summary, old[2], old[3]], tail=2)

    assert await store.load("cli:t") == [summary, old[2], old[3]]
    timed = await store.timed_messages("cli:t")
    assert [message for _, message in timed] == [summary, old[2], old[3]]
    shown = await store.shown("cli:t")
    assert shown.messages == [summary, old[2], old[3]]
    assert shown.older is True
    assert await page_view(store, "cli:t") == [old[0], old[1], summary, old[2], old[3]]


async def test_counts_unseen_and_activity_see_only_the_transcript(
    store: MessageStore,
) -> None:
    await store.ensure_session("cli:t", "cli")
    old = await seed(store, "cli:t", 4)
    summary = note("first")

    await store.shorten("cli:t", [summary, old[2], old[3]], tail=2)

    [session] = [s for s in await store.list_sessions() if s["thread"] == "cli:t"]
    assert session["count"] == 3
    timed = await store.timed_messages("cli:t")
    assert await store.last_message_at("cli:t") == timed[-1][0]
    assert (await store.unseen())["cli:t"] == [summary, old[2], old[3]]


async def test_two_shortenings_keep_every_message_once_and_each_line(
    store: MessageStore,
) -> None:
    old = await seed(store, "cli:t", 4)
    first = note("first")
    await store.shorten("cli:t", [first, old[2], old[3]], tail=2)
    newer = [msg(4), msg(5)]
    for message in newer:
        await store.append("cli:t", [message])
    second = note("second")

    await store.shorten("cli:t", [second, *newer], tail=2)

    assert await store.load("cli:t") == [second, *newer]
    assert await page_view(store, "cli:t") == [
        old[0],
        old[1],
        first,
        old[2],
        old[3],
        second,
        *newer,
    ]


async def test_a_pinned_request_kept_twice_appears_once_on_the_page(
    store: MessageStore,
) -> None:
    old = await seed(store, "cli:t", 4)
    first = note("first")
    await store.shorten("cli:t", [first, old[0], old[3]], tail=1)
    assert await store.load("cli:t") == [first, old[0], old[3]]

    second = note("second")
    await store.shorten("cli:t", [second, old[0], old[3]], tail=1)

    assert await store.load("cli:t") == [second, old[0], old[3]]
    page = await page_view(store, "cli:t")
    assert page == [old[0], old[1], old[2], first, second, old[3]]
    assert page.count(old[0]) == 1


async def test_shown_before_walks_every_older_row_once_in_order(
    store: MessageStore,
) -> None:
    old = await seed(store, "cli:t", 7)
    summary = note("first")
    await store.shorten("cli:t", [summary, old[5], old[6]], tail=2)

    shown = await store.shown("cli:t")
    assert shown.first_id is not None
    step = await store.shown_before("cli:t", shown.first_id, size=2)
    assert step.messages == [old[3], old[4]]
    assert step.older is True
    assert await page_view(store, "cli:t", size=2) == [
        *old[:5],
        summary,
        old[5],
        old[6],
    ]


async def test_a_step_never_starts_on_a_tool_row(store: MessageStore) -> None:
    call = {
        "role": "assistant",
        "tool_calls": [{"id": "c1", "name": "x", "arguments": "{}"}],
    }
    result = {"role": "tool", "tool_call_id": "c1", "content": "ok"}
    latest = msg(2)
    for message in [msg(0), msg(1), call, result, latest, msg(3)]:
        await store.append("cli:t", [message])
    await store.shorten("cli:t", [note("first"), msg(3)], tail=1)

    shown = await store.shown("cli:t")
    assert shown.first_id is not None
    step = await store.shown_before("cli:t", shown.first_id, size=2)

    assert step.messages[0]["role"] != "tool"
    assert step.messages[-3:] == [call, result, latest]


async def test_since_bounds_a_step_from_below(store: MessageStore) -> None:
    old = await seed(store, "cli:t", 7)
    await store.shorten("cli:t", [note("first"), old[5], old[6]], tail=2)
    shown = await store.shown("cli:t")
    assert shown.first_id is not None
    step = await store.shown_before("cli:t", shown.first_id, size=2)

    bounded = await store.shown_before("cli:t", shown.first_id, since=step.first_id)

    assert bounded.messages == [old[3], old[4]]
    assert bounded.older is True


async def test_call_messages_finds_a_folded_call(store: MessageStore) -> None:
    call: dict[str, Any] = {
        "role": "assistant",
        "tool_calls": [{"id": "call-7", "name": "x", "arguments": "{}"}],
    }
    result: dict[str, Any] = {
        "role": "tool",
        "tool_call_id": "call-7",
        "content": "out",
    }
    for message in [call, result, msg(1)]:
        await store.append("cli:t", [message])
    await store.shorten("cli:t", [note("first"), msg(1)], tail=1)

    assert await store.call_messages("cli:t", "call-7") == [call, result]
    assert await store.call_messages("cli:t", "call-9") == []


async def test_shortening_to_nothing_keeps_the_rows_for_the_page(
    store: MessageStore, factory: SessionFactory
) -> None:
    await seed(store, "cli:b", 3)

    await store.shorten("cli:b", [], tail=0)

    assert await store.load("cli:b") == []
    assert await row_count(factory) == 3


async def test_clear_and_delete_leave_no_folded_rows(
    store: MessageStore, factory: SessionFactory
) -> None:
    old = await seed(store, "cli:t", 4)
    await store.shorten("cli:t", [note("first"), old[2], old[3]], tail=2)
    await store.clear("cli:t")
    assert await row_count(factory) == 0

    old = await seed(store, "cli:t", 4)
    await store.shorten("cli:t", [note("first"), old[2], old[3]], tail=2)
    await store.delete_session("cli:t")
    assert await row_count(factory) == 0


async def test_a_failed_shortening_changes_nothing(
    store: MessageStore, factory: SessionFactory
) -> None:
    old = await seed(store, "cli:t", 4)
    before = await store.timed_messages("cli:t")
    async with factory() as db:
        await db.execute(
            text(
                "CREATE TRIGGER boom BEFORE UPDATE ON messages "
                "BEGIN SELECT RAISE(ABORT, 'died'); END"
            )
        )
        await db.commit()

    with pytest.raises(Exception, match="died"):
        await store.shorten("cli:t", [note("first"), old[2], old[3]], tail=2)

    assert await store.timed_messages("cli:t") == before
    assert await page_view(store, "cli:t") == old
    assert await row_count(factory) == 4


async def test_a_legacy_note_at_the_start_is_dropped_when_folded(
    store: MessageStore,
) -> None:
    # An earlier version's shortening left its note as the first row, with no
    # rows above it on the page.
    legacy = note("legacy")
    await store.append("cli:t", [legacy])
    old = await seed(store, "cli:t", 2)

    await store.shorten("cli:t", [note("first"), old[1]], tail=1)

    assert await page_view(store, "cli:t") == [old[0], note("first"), old[1]]


async def test_a_legacy_note_shows_no_line(store: MessageStore) -> None:
    legacy = note("legacy")
    await store.append("cli:t", [legacy, msg(2)])

    shown = await store.shown("cli:t")

    assert shown.messages == [legacy, msg(2)]
    assert shown.older is False


async def test_a_database_from_before_the_column_gains_it_and_keeps_its_rows(
    engine: AsyncEngine, store: MessageStore
) -> None:
    messages = await seed(store, "cli:t", 3)
    async with engine.begin() as conn:
        await conn.execute(text("ALTER TABLE messages DROP COLUMN only_for"))

    await init_schema(engine)

    assert await store.load("cli:t") == messages
