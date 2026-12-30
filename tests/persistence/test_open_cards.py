"""Open cards kept across a restart: numbers are never reused, leftovers listed."""

from pathlib import Path

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine

from chief.approval_tools import outcome_pair
from chief.gate_outcomes import Outcome
from chief.persistence.db import init_schema, make_engine, make_session_factory
from chief.persistence.open_cards import OpenCard, OpenCardStore
from chief.persistence.store import MessageStore


def store_on(engine: AsyncEngine) -> OpenCardStore:
    return OpenCardStore(make_session_factory(engine))


async def test_a_card_number_is_not_reused_after_a_restart(
    engine: AsyncEngine,
) -> None:
    card_id = await store_on(engine).open("web:a", "shell ls")
    await store_on(engine).close(card_id)
    next_id = await store_on(engine).open("web:a", "shell ls")
    assert next_id > card_id


async def test_a_card_left_open_is_listed_with_its_thread_call_and_held_state(
    engine: AsyncEngine,
) -> None:
    store = store_on(engine)
    card_id = await store.open("web:a", "shell ls")
    await store.mark(card_id, held=True)
    assert await store_on(engine).left_open() == [
        OpenCard(card_id, "web:a", "shell ls", True)
    ]


async def test_a_closed_card_is_not_listed(engine: AsyncEngine) -> None:
    store = store_on(engine)
    card_id = await store.open("web:a", "shell ls")
    await store.close(card_id)
    await store.mark(card_id, held=True)
    assert await store.left_open() == []


async def test_an_answer_is_kept_on_its_open_card(engine: AsyncEngine) -> None:
    card_id = await store_on(engine).open("web:a", "shell ls")
    await store_on(engine).answer(card_id, "once")
    assert await store_on(engine).left_open() == [
        OpenCard(card_id, "web:a", "shell ls", False, "once")
    ]


async def test_an_answer_for_a_closed_card_is_refused(engine: AsyncEngine) -> None:
    store = store_on(engine)
    card_id = await store.open("web:a", "shell ls")
    await store.close(card_id)
    with pytest.raises(LookupError):
        await store.answer(card_id, "once")


async def test_a_database_with_open_cards_but_no_answer_column_gets_the_column(
    tmp_path: Path,
) -> None:
    engine = make_engine(tmp_path / "chief.db")
    async with engine.begin() as conn:
        await conn.execute(
            text(
                "CREATE TABLE open_cards (id INTEGER PRIMARY KEY AUTOINCREMENT, "
                "thread_key VARCHAR, call VARCHAR, held BOOLEAN DEFAULT 0)"
            )
        )
        await conn.execute(
            text(
                "INSERT INTO open_cards (thread_key, call, held) "
                "VALUES ('web:a', 'x', 0)"
            )
        )
    await init_schema(engine)
    store = store_on(engine)
    assert await store.left_open() == [OpenCard(1, "web:a", "x", False)]
    await store.answer(1, "deny")
    assert await store.left_open() == [OpenCard(1, "web:a", "x", False, "deny")]
    await engine.dispose()


async def test_a_v0262_database_gets_the_open_cards_table(tmp_path: Path) -> None:
    # v0.26.2 predates open_cards: its file has the other tables and no such table.
    engine = make_engine(tmp_path / "chief.db")
    await init_schema(engine)
    async with engine.begin() as conn:
        await conn.execute(text("DROP TABLE open_cards"))
    await init_schema(engine)
    assert await store_on(engine).left_open() == []
    await engine.dispose()


async def test_storing_a_card_outcome_forgets_the_card_in_the_same_commit(
    engine: AsyncEngine,
) -> None:
    cards = store_on(engine)
    card_id = await cards.open("web:a", "shell ls")
    pair = outcome_pair(card_id, Outcome("denied", "denied #1: shell ls did not run."))
    await MessageStore(make_session_factory(engine)).append("web:a", pair)
    assert await cards.left_open() == []


async def test_a_card_outcome_that_is_not_stored_keeps_the_card(
    engine: AsyncEngine,
) -> None:
    cards = store_on(engine)
    card_id = await cards.open("web:a", "shell ls")
    factory = make_session_factory(engine)
    async with factory() as db:
        await db.execute(
            text(
                "CREATE TRIGGER boom BEFORE INSERT ON messages "
                "BEGIN SELECT RAISE(ABORT, 'died'); END"
            )
        )
        await db.commit()
    pair = outcome_pair(card_id, Outcome("denied", "denied #1: shell ls did not run."))
    with pytest.raises(Exception, match="died"):
        await MessageStore(factory).append("web:a", pair)
    assert [c.id for c in await cards.left_open()] == [card_id]
