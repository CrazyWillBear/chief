"""A session stamps the end of every turn, which is what the idle timer counts."""

import asyncio
from datetime import UTC, datetime, timedelta

import pytest

from chief.agent.session import Session
from chief.persistence.store import MessageStore
from chief.provider.base import ProviderError
from chief.tools import ToolRegistry
from tests.fakes import FakeProvider, text_turn

LONG_AGO = datetime(2026, 1, 1, tzinfo=UTC)


def session_for(store: MessageStore, provider: FakeProvider) -> Session:
    return Session(
        thread_key="t",
        provider=provider,
        tools=ToolRegistry(),
        store=store,
        model="m",
        system_prompt="s",
        history=[],
        turn_semaphore=asyncio.Semaphore(1),
    )


async def ended_just_now(store: MessageStore) -> bool:
    state = await store.idle_state("t")
    assert state is not None and state.last_turn_at is not None
    return datetime.now(UTC) - state.last_turn_at < timedelta(seconds=30)


async def test_a_turn_stamps_its_end_and_reopens_the_idle_stretch(
    store: MessageStore,
) -> None:
    await store.ensure_session("t", "cli")
    await store.mark_turn_ended("t", LONG_AGO)
    await store.mark_idle_compacted("t", LONG_AGO)
    session = session_for(store, FakeProvider([text_turn("hi")]))

    await session.run_turn("q", lambda _: asyncio.sleep(0), sender="owner")

    state = await store.idle_state("t")
    assert state is not None and not state.compacted
    assert await ended_just_now(store)


async def test_a_turn_that_errors_still_stamps_its_end(store: MessageStore) -> None:
    await store.ensure_session("t", "cli")
    session = session_for(store, FakeProvider([ProviderError("boom")]))

    with pytest.raises(ProviderError):
        await session.run_turn("q", lambda _: asyncio.sleep(0), sender="owner")

    assert await ended_just_now(store)


async def test_a_failure_to_stamp_never_costs_the_reply(
    store: MessageStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    await store.ensure_session("t", "cli")

    async def broken(thread_key: str, at: datetime) -> None:
        raise RuntimeError("database is locked")

    monkeypatch.setattr(store, "mark_turn_ended", broken)
    session = session_for(store, FakeProvider([text_turn("the reply")]))

    result = await session.run_turn("q", lambda _: asyncio.sleep(0), sender="owner")

    assert result.text == "the reply"


class CountingGate:
    def __init__(self) -> None:
        self.left = 0

    async def enter_turn(self) -> None:
        return None

    def leave_turn(self) -> None:
        self.left += 1

    async def fire_if_requested(self) -> None:
        return None


async def test_a_cancelled_stamp_still_lets_the_restart_gate_go(
    store: MessageStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    await store.ensure_session("t", "cli")

    async def cancelled(thread_key: str, at: datetime) -> None:
        raise asyncio.CancelledError

    monkeypatch.setattr(store, "mark_turn_ended", cancelled)
    gate = CountingGate()
    session = Session(
        thread_key="t",
        provider=FakeProvider([text_turn("hi")]),
        tools=ToolRegistry(),
        store=store,
        model="m",
        system_prompt="s",
        history=[],
        turn_semaphore=asyncio.Semaphore(1),
        restart_gate=gate,
    )

    with pytest.raises(asyncio.CancelledError):
        await session.run_turn("q", lambda _: asyncio.sleep(0), sender="owner")

    assert gate.left == 1  # a restart waiting on this turn is not stuck
