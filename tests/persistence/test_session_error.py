"""A thread's last error is kept on its session row until its next turn or a clear."""

from pathlib import Path

from sqlalchemy import text

from chief.persistence.db import init_schema, make_engine, make_session_factory
from chief.persistence.store import MessageStore


async def test_the_error_column_is_added_to_a_database_that_predates_it(
    tmp_path: Path,
) -> None:
    engine = make_engine(tmp_path / "old.db")
    async with engine.begin() as conn:
        await conn.execute(
            text(
                "CREATE TABLE sessions (thread_key VARCHAR NOT NULL PRIMARY KEY, "
                "channel VARCHAR NOT NULL, created_at DATETIME NOT NULL)"
            )
        )
        await conn.execute(
            text("INSERT INTO sessions VALUES ('t', 'cli', '2026-01-01')")
        )
    await init_schema(engine)
    store = MessageStore(make_session_factory(engine))
    assert await store.error_of("t") is None
    await engine.dispose()


async def test_an_error_is_kept_until_it_is_set_back_to_none(
    store: MessageStore,
) -> None:
    await store.ensure_session("web:a", "web")
    await store.set_error("web:a", "the provider timed out")
    assert await store.error_of("web:a") == "the provider timed out"
    await store.set_error("web:a", None)
    assert await store.error_of("web:a") is None


async def test_a_listing_carries_each_threads_error(store: MessageStore) -> None:
    await store.ensure_session("web:a", "web")
    await store.ensure_session("web:b", "web")
    await store.set_error("web:a", "boom")
    listed = {r["thread"]: r["error"] for r in await store.list_sessions()}
    assert listed == {"web:a": "boom", "web:b": None}


async def test_a_clear_wipes_the_error_with_the_transcript(
    store: MessageStore,
) -> None:
    await store.ensure_session("web:a", "web")
    await store.set_error("web:a", "boom")
    await store.clear("web:a")
    assert await store.error_of("web:a") is None


async def test_an_error_for_a_thread_with_no_row_is_ignored(
    store: MessageStore,
) -> None:
    await store.set_error("web:nope", "boom")
    assert await store.error_of("web:nope") is None
