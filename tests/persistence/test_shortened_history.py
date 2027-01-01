"""A shortened chat keeps its folded rows for the page, out of the model's view."""

from collections.abc import Awaitable, Callable
from typing import Any

import pytest
from sqlalchemy import event, func, inspect, select, text
from sqlalchemy.ext.asyncio import AsyncEngine

from chief.persistence.db import SessionFactory, init_schema, make_session_factory
from chief.persistence.models import MessageRow
from chief.persistence.store import MessageStore
from chief.provider.base import NOTE_PREFIX

MODEL_INDEX = "ix_messages_model_view"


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


def step(call_id: str, text: str) -> list[dict[str, Any]]:
    """A call and its result, both holding ``text``."""
    call = {"id": call_id, "function": {"name": "x", "arguments": text}}
    return [
        {"role": "assistant", "content": None, "tool_calls": [call]},
        {"role": "tool", "tool_call_id": call_id, "content": text},
    ]


async def test_a_trimmed_message_stays_in_full_on_the_page_below_the_line(
    store: MessageStore,
) -> None:
    whole, cut = step("c1", "long text"), step("c1", "lo..xt")
    old = [msg(0), msg(1), *whole, msg(2)]
    await store.append("cli:t", old)
    first = note("first")

    await store.shorten("cli:t", [first, *cut, msg(2)], tail=3)

    assert await store.load("cli:t") == [first, *cut, msg(2)]
    shown = await store.shown("cli:t")
    assert shown.messages == [first, *whole, msg(2)]
    assert shown.first_id is not None
    above = await store.shown_before("cli:t", shown.first_id)
    assert (above.messages, above.older) == ([msg(0), msg(1)], False)
    assert await store.call_messages("cli:t", "c1") == whole


async def test_a_message_trimmed_again_and_again_stays_once_and_in_full(
    store: MessageStore,
) -> None:
    whole = step("c1", "long text")
    old = [msg(0), msg(1), *whole, msg(2)]
    await store.append("cli:t", old)
    lines = [note("first"), note("second"), note("third"), note("fourth")]
    cut, shorter = step("c1", "lo..xt"), step("c1", "l..t")

    await store.shorten("cli:t", [lines[0], msg(1), *cut, msg(2)], tail=4)
    await store.shorten("cli:t", [lines[1], *cut, msg(2)], tail=3)  # kept as it is
    assert (await store.shown("cli:t")).messages == [lines[1], *whole, msg(2)]
    await store.shorten("cli:t", [lines[2], *shorter, msg(2)], tail=3)  # cut again
    assert await store.load("cli:t") == [lines[2], *shorter, msg(2)]
    assert (await store.shown("cli:t")).messages == [lines[2], *whole, msg(2)]
    await store.shorten("cli:t", [lines[3], shorter[1], msg(2)], tail=2)  # half folded

    page = [msg(0), lines[0], msg(1), lines[1], lines[2], whole[0], lines[3]]
    assert await page_view(store, "cli:t") == [*page, whole[1], msg(2)]
    assert await page_view(store, "cli:t", size=1) == [*page, whole[1], msg(2)]
    assert await store.load("cli:t") == [lines[3], shorter[1], msg(2)]
    assert await store.call_messages("cli:t", "c1") == whole


async def test_a_pinned_copy_kept_in_the_tail_does_not_reach_the_page(
    store: MessageStore,
) -> None:
    whole, cut = step("c1", "long text"), step("c1", "lo..xt")
    await store.append("cli:t", [msg(0), msg(1), *whole])
    first, second = note("first"), note("second")
    await store.shorten("cli:t", [first, msg(0), *cut], tail=2)

    await store.shorten("cli:t", [second, msg(0), *cut], tail=3)

    assert await store.load("cli:t") == [second, msg(0), *cut]
    page = await page_view(store, "cli:t")
    assert page == [msg(0), msg(1), first, second, *whole]


async def test_a_trimmed_message_counts_once_and_keeps_its_time(
    store: MessageStore, factory: SessionFactory
) -> None:
    await store.ensure_session("cli:t", "cli")
    whole, cut = step("c1", "long text"), step("c1", "lo..xt")
    await store.append("cli:t", [msg(0)])
    for message in whole:
        await store.append("cli:t", [message])
    before = [at for at, _ in await store.timed_messages("cli:t")]
    summary = note("first")

    await store.shorten("cli:t", [summary, *cut], tail=2)

    [session] = await store.list_sessions()
    assert session["count"] == 3
    assert (await store.unseen())["cli:t"] == [summary, *cut]
    timed = await store.timed_messages("cli:t")
    assert [at for at, _ in timed[1:]] == before[1:]
    await store.clear("cli:t")
    assert await row_count(factory) == 0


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


async def _steps(engine: AsyncEngine, read: Callable[[], Awaitable[Any]]) -> list[str]:
    """How sqlite finds the rows of the first query ``read`` makes."""
    asked: list[tuple[str, Any]] = []

    def note_query(conn: Any, cursor: Any, sql: str, values: Any, *_: Any) -> None:
        asked.append((sql, values))

    event.listen(engine.sync_engine, "before_cursor_execute", note_query)
    await read()
    event.remove(engine.sync_engine, "before_cursor_execute", note_query)
    sql, values = asked[0]
    async with engine.connect() as conn:
        plan = await conn.exec_driver_sql(f"EXPLAIN QUERY PLAN {sql}", values)
        # Newer sqlite versions say so when the index alone answers the query.
        return [step.detail.replace("COVERING INDEX", "INDEX") for step in plan]


@pytest.mark.parametrize(
    ("read", "step"),
    [
        pytest.param(
            lambda store: store.list_sessions(),
            f"SEARCH messages USING INDEX {MODEL_INDEX} (thread_key=?) LEFT-JOIN",
            id="session list",
        ),
        pytest.param(
            lambda store: store.unseen(),
            f"SCAN messages USING INDEX {MODEL_INDEX}",
            id="unseen",
        ),
        pytest.param(
            lambda store: store.load("cli:t"),
            f"SEARCH messages USING INDEX {MODEL_INDEX} (thread_key=?)",
            id="load",
        ),
        pytest.param(
            lambda store: store.shown("cli:t"),
            f"SEARCH messages USING INDEX {MODEL_INDEX} (thread_key=?)",
            id="newest note",
        ),
    ],
)
async def test_what_the_model_reads_is_found_without_the_older_rows(
    engine: AsyncEngine,
    store: MessageStore,
    read: Callable[[MessageStore], Awaitable[Any]],
    step: str,
) -> None:
    steps = await _steps(engine, lambda: read(store))

    assert step in steps
    assert "SCAN messages" not in steps
    assert not [found for found in steps if "TEMP B-TREE" in found]


@pytest.mark.parametrize(
    "lacks",
    [
        pytest.param([], id="index"),
        pytest.param(["ALTER TABLE messages DROP COLUMN only_for"], id="column too"),
    ],
)
async def test_a_database_from_before_gains_what_it_lacks_and_keeps_its_rows(
    engine: AsyncEngine, store: MessageStore, lacks: list[str]
) -> None:
    messages = await seed(store, "cli:t", 3)
    async with engine.begin() as conn:
        for statement in [f"DROP INDEX {MODEL_INDEX}", *lacks]:
            await conn.execute(text(statement))
        await conn.execute(text("PRAGMA user_version = 0"))  # from before versions

    await init_schema(engine)
    await init_schema(engine)  # the next boot finds it there

    assert await store.load("cli:t") == messages
    async with engine.connect() as conn:
        indexes = await conn.run_sync(lambda c: inspect(c).get_indexes("messages"))
    assert MODEL_INDEX in {index["name"] for index in indexes}
