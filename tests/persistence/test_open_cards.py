"""Open cards kept across a restart: numbers are never reused, leftovers listed."""

from sqlalchemy.ext.asyncio import AsyncEngine

from chief.persistence.db import make_session_factory
from chief.persistence.open_cards import OpenCard, OpenCardStore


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
