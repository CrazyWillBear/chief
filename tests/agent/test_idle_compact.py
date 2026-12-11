"""The idle-compaction service: which threads it compacts, and when."""

import asyncio
from datetime import UTC, datetime, timedelta

import pytest

from chief.agent.compaction import Compactor
from chief.agent.idle_compact import IdleCompactService
from chief.agent.manager import SessionManager
from chief.persistence.store import MessageStore
from chief.provider.base import ProviderError
from chief.tools import ToolRegistry
from tests.agent.test_compaction import FixedWindow, chat
from tests.fakes import FakeProvider, Turn, text_turn

NOW = datetime(2026, 12, 1, 12, 0, tzinfo=UTC)
HOUR = timedelta(hours=1)


def service_for(
    store: MessageStore, script: list[Turn], *, global_s: int = 0
) -> tuple[IdleCompactService, SessionManager, FakeProvider]:
    provider = FakeProvider(script)
    manager = SessionManager(
        provider=provider,
        tools_factory=lambda thread, channel: ToolRegistry(),
        store=store,
        default_model="m",
        system_prompt="s",
        max_concurrent=1,
        compactor=Compactor(provider, "m", FixedWindow(10_000_000)),
    )
    return IdleCompactService(store, manager, global_s=global_s), manager, provider


async def idle_thread(
    store: MessageStore,
    key: str,
    ago: timedelta,
    *,
    setting: int | None = None,
    turns: int = 20,
) -> None:
    """Make a thread whose last turn ended ``ago`` before ``NOW``."""
    await store.ensure_session(key, "cli")
    await store.append(key, chat(turns))
    await store.mark_turn_ended(key, NOW - ago)
    await store.set_idle_compact_s(key, setting)


async def compacted(store: MessageStore, key: str) -> bool:
    state = await store.idle_state(key)
    assert state is not None
    return state.compacted


async def test_a_due_thread_compacts_once_and_then_waits_for_a_new_turn(
    store: MessageStore,
) -> None:
    service, manager, provider = service_for(
        store, [text_turn("note"), text_turn("reply"), text_turn("second note")]
    )
    await idle_thread(store, "a", 2 * HOUR, setting=3600)

    await service.tick(NOW)
    assert len(provider.calls) == 1 and await compacted(store, "a")
    assert len(await store.load("a")) == 11  # the note and the kept tail
    await service.tick(NOW + HOUR)
    assert len(provider.calls) == 1  # once per idle stretch

    session = manager.peek("a")
    assert session is not None
    await session.run_turn("back again", lambda _: asyncio.sleep(0), sender="owner")
    assert not await compacted(store, "a")  # a turn opens a new stretch
    await service.tick(datetime.now(UTC) + 2 * HOUR)
    assert len(provider.calls) == 3 and await compacted(store, "a")


async def test_a_thread_that_has_not_idled_long_enough_is_left_alone(
    store: MessageStore,
) -> None:
    service, _, provider = service_for(store, [])
    await idle_thread(store, "a", timedelta(minutes=10), setting=3600)
    await service.tick(NOW)
    assert provider.calls == [] and not await compacted(store, "a")


async def test_idle_compaction_is_off_until_a_thread_or_the_global_turns_it_on(
    store: MessageStore,
) -> None:
    service, _, provider = service_for(store, [text_turn("note")])
    await idle_thread(store, "a", 100 * HOUR)  # no setting of its own
    await service.tick(NOW)
    assert provider.calls == []
    service.global_s = 3600  # the live value, as /idle-compact global sets it
    await service.tick(NOW)
    assert len(provider.calls) == 1 and await compacted(store, "a")


async def test_a_threads_own_setting_beats_the_global_one(store: MessageStore) -> None:
    service, _, provider = service_for(store, [text_turn("note")], global_s=7200)
    await idle_thread(store, "off", 5 * HOUR, setting=0)  # pinned off under a global on
    await idle_thread(store, "soon", HOUR, setting=1800)  # sooner than the global
    await idle_thread(store, "later", HOUR)  # follows the global: not yet due
    await service.tick(NOW)
    assert len(provider.calls) == 1
    assert [await compacted(store, k) for k in ("off", "soon", "later")] == [
        False,
        True,
        False,
    ]


async def test_a_busy_thread_is_skipped_and_tried_again_at_the_next_check(
    store: MessageStore,
) -> None:
    service, manager, provider = service_for(store, [text_turn("note")])
    await idle_thread(store, "a", 2 * HOUR, setting=3600)
    session = await manager.get_or_create("a", "cli")
    async with session.lock:  # a turn is running
        await service.tick(NOW)
    assert provider.calls == [] and not await compacted(store, "a")
    await service.tick(NOW)
    assert len(provider.calls) == 1 and await compacted(store, "a")


async def test_an_owner_message_queued_behind_an_idle_compaction_is_told(
    store: MessageStore,
) -> None:
    service, manager, provider = service_for(
        store, [text_turn("note"), text_turn("the reply")]
    )
    await idle_thread(store, "a", 2 * HOUR, setting=3600)
    provider.gate = asyncio.Event()  # holds the note call, and with it the lock
    told = asyncio.Event()

    async def on_compact() -> None:
        told.set()

    compaction = asyncio.create_task(service.tick(NOW))
    await provider.entered.wait()
    session = manager.peek("a")
    assert session is not None
    turn = asyncio.create_task(
        session.run_turn(
            "hi", lambda _: asyncio.sleep(0), "owner", on_compact=on_compact
        )
    )
    await asyncio.wait_for(told.wait(), 5)
    assert not turn.done()  # it waits for the compaction, and now knows why
    provider.gate.set()
    await compaction
    assert (await turn).text == "the reply"
    assert not await compacted(store, "a")  # the turn that followed reopened it


async def test_a_thread_with_nothing_to_compact_is_marked_done(
    store: MessageStore,
) -> None:
    service, _, provider = service_for(store, [])
    await idle_thread(store, "a", 2 * HOUR, setting=3600, turns=2)
    await service.tick(NOW)
    assert provider.calls == [] and await compacted(store, "a")


async def test_a_failed_compaction_is_retried_once_then_given_up(
    store: MessageStore,
) -> None:
    service, _, provider = service_for(
        store, [ProviderError("down"), ProviderError("down")]
    )
    await idle_thread(store, "a", 2 * HOUR, setting=3600)
    await service.tick(NOW)
    assert len(provider.calls) == 1 and not await compacted(store, "a")
    await service.tick(NOW)
    assert len(provider.calls) == 2 and await compacted(store, "a")
    await service.tick(NOW)
    assert len(provider.calls) == 2  # it waits for the thread's next turn


async def test_a_retry_that_works_clears_the_failure(store: MessageStore) -> None:
    service, _, provider = service_for(store, [ProviderError("down"), text_turn("n")])
    await idle_thread(store, "a", 2 * HOUR, setting=3600)
    await service.tick(NOW)
    await service.tick(NOW)
    assert len(provider.calls) == 2 and await compacted(store, "a")
    assert len(await store.load("a")) == 11


async def test_one_thread_crashing_never_stops_the_others(
    store: MessageStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    service, manager, _ = service_for(store, [text_turn("note")])
    await idle_thread(store, "bad", 2 * HOUR, setting=3600)
    await idle_thread(store, "good", 2 * HOUR, setting=3600)
    real = manager.compact

    async def flaky(thread_key: str, focus: str | None = None) -> object:
        if thread_key == "bad":
            raise RuntimeError("a bug")
        return await real(thread_key, focus)

    monkeypatch.setattr(manager, "compact", flaky)
    await service.tick(NOW)
    assert await compacted(store, "good") and not await compacted(store, "bad")
    await service.tick(NOW)  # the crash counts as a failure: one retry, then done
    assert await compacted(store, "bad")


async def test_the_timer_survives_a_restart(store: MessageStore) -> None:
    before, _, _ = service_for(store, [])
    await idle_thread(store, "a", 2 * HOUR, setting=3600)  # idle through the restart
    del before
    after, _, provider = service_for(store, [text_turn("note")])
    await after.tick(NOW)
    assert len(provider.calls) == 1 and await compacted(store, "a")


async def test_the_loop_keeps_ticking_after_a_tick_fails(
    store: MessageStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    _, manager, _ = service_for(store, [])
    service = IdleCompactService(store, manager, check_seconds=0.01)
    ticks = 0
    twice = asyncio.Event()

    async def tick(now: datetime | None = None) -> None:
        nonlocal ticks
        ticks += 1
        if ticks == 1:
            raise RuntimeError("db hiccup")
        twice.set()

    monkeypatch.setattr(service, "tick", tick)
    service.start()
    try:
        await asyncio.wait_for(twice.wait(), timeout=2)
    finally:
        await service.stop()
    assert ticks >= 2
