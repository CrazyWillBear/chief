"""A thread's idle-compaction setting and timer live on its session row."""

from datetime import UTC, datetime, timedelta
from pathlib import Path

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine

from chief.persistence.db import init_schema, make_engine, make_session_factory
from chief.persistence.settings import IdleState
from chief.persistence.store import MessageStore

T0 = datetime(2026, 12, 1, 9, 0, tzinfo=UTC)


async def test_the_idle_columns_are_added_to_a_database_that_predates_them(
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
    assert await store.idle_state("t") == IdleState("t", None, None, False)
    await engine.dispose()


async def test_a_thread_with_no_row_has_no_idle_state(store: MessageStore) -> None:
    assert await store.idle_state("nope") is None
    await store.set_idle_compact_s("nope", 600)  # ignored, like every setting
    await store.mark_turn_ended("nope", T0)
    assert await store.idle_state("nope") is None


async def test_the_setting_is_kept_per_thread(store: MessageStore) -> None:
    await store.ensure_session("a", "cli")
    await store.ensure_session("b", "cli")
    await store.set_idle_compact_s("a", 1800)
    await store.set_idle_compact_s("b", 0)
    assert (await store.idle_state("a")).setting == 1800  # type: ignore[union-attr]
    assert (await store.idle_state("b")).setting == 0  # type: ignore[union-attr]
    assert await store.idle_pins() == {"a": 1800, "b": 0}
    await store.set_idle_compact_s("a", None)
    assert await store.idle_pins() == {"b": 0}


async def test_clearing_every_pin_leaves_the_timers_alone(store: MessageStore) -> None:
    await store.ensure_session("a", "cli")
    await store.set_idle_compact_s("a", 60)
    await store.mark_turn_ended("a", T0)
    await store.clear_idle_pins()
    assert await store.idle_state("a") == IdleState("a", None, T0, False)


async def test_a_turn_ending_starts_the_timer_over(store: MessageStore) -> None:
    await store.ensure_session("t", "cli")
    await store.mark_turn_ended("t", T0)
    await store.mark_idle_compacted("t", T0)
    assert await store.idle_state("t") == IdleState("t", None, T0, True)
    later = T0 + timedelta(hours=2)
    await store.mark_turn_ended("t", later)
    # Read back as UTC, though sqlite stores no zone.
    assert await store.idle_state("t") == IdleState("t", None, later, False)


async def test_a_compaction_of_an_older_idle_stretch_does_not_close_a_newer_one(
    store: MessageStore,
) -> None:
    await store.ensure_session("t", "cli")
    await store.mark_turn_ended("t", T0)
    await store.mark_turn_ended("t", T0 + timedelta(minutes=5))  # a turn landed
    await store.mark_idle_compacted("t", T0)  # for the stretch that just ended
    state = await store.idle_state("t")
    assert state is not None and not state.compacted


async def test_only_threads_with_a_running_timer_are_candidates(
    store: MessageStore,
) -> None:
    for name in ("never", "running", "done"):
        await store.ensure_session(name, "cli")
    await store.mark_turn_ended("running", T0)
    await store.mark_turn_ended("done", T0)
    await store.mark_idle_compacted("done", T0)
    assert [s.thread_key for s in await store.idle_candidates()] == ["running"]


async def test_the_idle_state_survives_a_new_store_over_the_same_file(
    engine: AsyncEngine, store: MessageStore
) -> None:
    await store.ensure_session("t", "cli")
    await store.set_idle_compact_s("t", 900)
    await store.mark_turn_ended("t", T0)
    reopened = MessageStore(make_session_factory(engine))
    assert await reopened.idle_state("t") == IdleState("t", 900, T0, False)
