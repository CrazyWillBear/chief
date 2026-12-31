"""Stopping the daemon while a turn runs ends that turn, and its message stays
recorded for the next boot. Each test is cut off by outcome, never by timing:
a stuck turn fails the bounded wait rather than sleeping for a fixed time."""

import asyncio
import contextlib
import json
import logging
from datetime import datetime
from pathlib import Path

import pytest
from sqlalchemy.exc import OperationalError

from chief.adapters.base import OWNER, Message
from chief.boot.app import App, build_app
from chief.budget import Budget
from chief.config import Config
from chief.entrypoint import resume_messages
from chief.persistence import stopping
from chief.persistence.stopping import STOP_DB_POLL
from chief.restart.resume import resume_plan
from tests.boot.test_app import make_config
from tests.fakes import FakeProvider, text_turn

THREAD = "cli:home"
BOUND = 10  # seconds; a turn still running after this is a failure, not a slow pass


def ping() -> Message:
    return Message(channel="cli", sender=OWNER, thread_key=THREAD, text="ping")


async def boot(
    config: Config, provider: FakeProvider
) -> tuple[App, list[asyncio.Task[None]]]:
    """Boot as amain does: last process's leftovers held, then resumed."""
    app = await build_app(config, provider=provider)
    plan = resume_plan(app.inflight.take_interrupted() if app.inflight else [])
    app.dispatcher.hold(list(plan))
    await app.start()
    return app, await resume_messages(app, plan)


async def ended(turn: asyncio.Task[None]) -> None:
    """Wait, without cancelling, for a turn to end; still running is a failure.

    Cancelling here would be wrong: a turn that swallows the cancel would then
    hang the wait itself.
    """
    done, _ = await asyncio.wait({turn}, timeout=BOUND)
    assert done, "the turn is still running after the stop"


async def cancel_until_done(turn: asyncio.Task[None]) -> None:
    """Cut a turn off for cleanup, retrying, since a swallowed cancel is lost."""
    async with asyncio.timeout(BOUND):
        while not turn.done():
            turn.cancel()
            await asyncio.wait({turn}, timeout=0.1)


async def answered_on_next_boot(config: Config) -> FakeProvider:
    """Boot again over the same home and let its resumed turns finish."""
    provider = FakeProvider([text_turn("answered")])
    app, resuming = await boot(config, provider)
    await asyncio.wait_for(asyncio.gather(*resuming), BOUND)
    await app.stop()
    return provider


async def test_stop_ends_a_turn_whose_read_swallows_the_cancel(
    tmp_path: Path, sock_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    reading = asyncio.Event()
    never = asyncio.Event()

    async def read_swallowing_cancel(self: Budget, start: datetime) -> float:
        reading.set()
        with contextlib.suppress(asyncio.CancelledError):
            await never.wait()
        return 0.0

    monkeypatch.setattr(Budget, "_spent_since", read_swallowing_cancel)
    provider = FakeProvider([])
    provider.route("ping", [text_turn("late")], hold=asyncio.Event())  # never set
    app, _ = await boot(make_config(tmp_path, sock_path), provider)
    turn = asyncio.create_task(app.dispatcher.handle(ping()))
    try:
        await asyncio.wait_for(reading.wait(), BOUND)
        await asyncio.wait_for(app.stop(), BOUND)
        await ended(turn)
    finally:
        await cancel_until_done(turn)


async def test_a_read_that_turns_the_cancel_into_an_error_keeps_the_record(
    tmp_path: Path, sock_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = make_config(tmp_path, sock_path)
    reading = asyncio.Event()
    never = asyncio.Event()

    async def read_failing_on_cancel(self: Budget, start: datetime) -> float:
        reading.set()
        try:
            await never.wait()
        except asyncio.CancelledError as exc:
            failure = Exception("no active connection")
            raise OperationalError("SELECT", {}, failure) from exc
        return 0.0

    monkeypatch.setattr(Budget, "_spent_since", read_failing_on_cancel)
    app, _ = await boot(config, FakeProvider([text_turn("never")]))
    replies: list[str] = []
    adapter = app.dispatcher.adapter("cli")
    real_send = adapter.send

    async def record(thread_key: str, text: str) -> None:
        replies.append(text)
        await real_send(thread_key, text)

    monkeypatch.setattr(adapter, "send", record)
    turn = asyncio.create_task(app.dispatcher.handle(ping()))
    try:
        await asyncio.wait_for(reading.wait(), BOUND)
        await asyncio.wait_for(app.stop(), BOUND)
        await ended(turn)
    finally:
        await cancel_until_done(turn)
    assert replies == []
    monkeypatch.undo()  # the next boot reads spend normally
    provider = await answered_on_next_boot(config)
    assert "ping" in json.dumps(provider.calls)


async def test_a_message_arriving_while_stopping_is_left_for_the_next_boot(
    tmp_path: Path, sock_path: Path
) -> None:
    config = make_config(tmp_path, sock_path)
    provider = FakeProvider([text_turn("never")])
    app, _ = await boot(config, provider)
    await app.dispatcher.aclose()
    await asyncio.wait_for(app.dispatcher.handle(ping()), BOUND)
    await app.stop()
    assert provider.calls == []
    next_boot = await answered_on_next_boot(config)
    assert "ping" in json.dumps(next_boot.calls)


async def test_a_stop_with_nothing_running_waits_for_no_turn(
    tmp_path: Path, sock_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # A stop that waited even one step would hang past the test's own limit.
    monkeypatch.setattr(stopping, "STOP_STEP", 1000.0)
    app, _ = await boot(make_config(tmp_path, sock_path), FakeProvider([]))
    await asyncio.wait_for(app.stop(), BOUND)


async def test_a_turn_that_ignores_the_cancel_is_logged_not_waited_for(
    tmp_path: Path,
    sock_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    monkeypatch.setattr(stopping, "STOP_LIMIT", 0.0)
    monkeypatch.setattr(stopping, "STOP_STEP", 0.0)
    reading = asyncio.Event()
    never = asyncio.Event()

    async def read_ignoring_cancels(self: Budget, start: datetime) -> float:
        reading.set()
        while not never.is_set():
            with contextlib.suppress(asyncio.CancelledError):
                await never.wait()
        return 0.0

    monkeypatch.setattr(Budget, "_spent_since", read_ignoring_cancels)
    provider = FakeProvider([text_turn("late")])
    app, _ = await boot(make_config(tmp_path, sock_path), provider)
    turn = asyncio.create_task(app.dispatcher.handle(ping()))
    try:
        await asyncio.wait_for(reading.wait(), BOUND)
        with caplog.at_level(logging.ERROR, logger="chief.dispatch"):
            await asyncio.wait_for(app.stop(), BOUND)
        assert not turn.done()
        assert THREAD in caplog.text
    finally:
        never.set()
        await ended(turn)


def database_closes_left() -> list[asyncio.Task[object]]:
    """The aiosqlite close tasks still pending on the loop."""
    return [
        task
        for task in asyncio.all_tasks()
        if "_terminate_graceful_close" in getattr(task.get_coro(), "__qualname__", "")
    ]


async def test_a_stop_leaves_a_turn_inside_a_database_call_until_it_leaves(
    tmp_path: Path, sock_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = make_config(tmp_path, sock_path)
    reading = asyncio.Event()
    release = asyncio.Event()
    never = asyncio.Event()
    cut_inside: list[str] = []

    async def read_held_in_session(self: Budget, start: datetime) -> float:
        async with self._factory():
            reading.set()
            try:
                await release.wait()
            except asyncio.CancelledError:
                cut_inside.append("cancelled inside a database call")
                raise
        await never.wait()  # outside the session, so the stop cuts it off here
        return 0.0

    monkeypatch.setattr(Budget, "_spent_since", read_held_in_session)
    app, _ = await boot(config, FakeProvider([]))
    turn = asyncio.create_task(app.dispatcher.handle(ping()))
    await asyncio.wait_for(reading.wait(), BOUND)

    stopping = asyncio.create_task(app.dispatcher.aclose())
    await asyncio.sleep(3 * STOP_DB_POLL)  # several rounds while it is held
    assert cut_inside == []
    assert not stopping.done()

    release.set()
    await asyncio.wait_for(stopping, BOUND)
    await ended(turn)
    assert cut_inside == []
    await app.stop()
    assert database_closes_left() == []

    monkeypatch.undo()
    next_boot = await answered_on_next_boot(config)
    assert "ping" in json.dumps(next_boot.calls)


async def test_a_resumed_turn_inside_a_database_call_survives_the_stop(
    tmp_path: Path, sock_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = make_config(tmp_path, sock_path)
    reading = asyncio.Event()
    release = asyncio.Event()
    never = asyncio.Event()
    cut_inside: list[str] = []
    state = {"hold": False}

    async def read(self: Budget, start: datetime) -> float:
        reading.set()
        if not state["hold"]:
            await never.wait()  # the first boot is stopped here, outside a session
            return 0.0
        async with self._factory():
            try:
                await release.wait()
            except asyncio.CancelledError:
                cut_inside.append("cancelled inside a database call")
                raise
        await never.wait()
        return 0.0

    monkeypatch.setattr(Budget, "_spent_since", read)
    first, _ = await boot(config, FakeProvider([]))
    turn = asyncio.create_task(first.dispatcher.handle(ping()))
    await asyncio.wait_for(reading.wait(), BOUND)
    await first.stop()
    await ended(turn)
    reading.clear()
    state["hold"] = True

    second, resuming = await boot(config, FakeProvider([]))
    await asyncio.wait_for(reading.wait(), BOUND)
    stopping = asyncio.create_task(second.stop())
    await asyncio.sleep(3 * STOP_DB_POLL)
    assert cut_inside == []
    assert not stopping.done()

    release.set()
    await asyncio.wait_for(stopping, BOUND)
    for resumed in resuming:
        await ended(resumed)
    assert cut_inside == []
    assert database_closes_left() == []

    monkeypatch.undo()
    next_boot = await answered_on_next_boot(config)
    assert "ping" in json.dumps(next_boot.calls)
