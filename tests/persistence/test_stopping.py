"""Ending background tasks at a stop: cancelled, but never inside a database call."""

import asyncio
import logging

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine

from chief.persistence import stopping
from chief.persistence.db import make_session_factory
from chief.persistence.stopping import end_tasks, finish_tasks

BOUND = 10


async def test_a_task_outside_the_database_is_cancelled_and_awaited() -> None:
    task = asyncio.create_task(asyncio.Event().wait())
    await asyncio.wait_for(end_tasks([task]), BOUND)
    assert task.cancelled()


async def test_a_task_inside_the_database_is_cancelled_only_once_it_leaves(
    engine: AsyncEngine,
) -> None:
    factory = make_session_factory(engine)
    inside, release = asyncio.Event(), asyncio.Event()
    left: list[str] = []

    async def work() -> None:
        async with factory() as db:
            await db.execute(text("CREATE TABLE kept (n INTEGER)"))
            inside.set()
            await release.wait()
            await db.commit()
        left.append("committed")
        await asyncio.Event().wait()

    task = asyncio.create_task(work())
    await asyncio.wait_for(inside.wait(), BOUND)
    ending = asyncio.create_task(end_tasks([task]))
    asyncio.get_running_loop().call_soon(release.set)
    await asyncio.wait_for(ending, BOUND)

    assert left == ["committed"]
    assert task.cancelled()
    async with factory() as db:
        assert (await db.scalars(text("SELECT n FROM kept"))).all() == []


async def test_a_cancelled_task_cleans_up_while_another_is_in_the_database(
    engine: AsyncEngine, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(stopping, "STOP_DB_POLL", 0.0)  # look again at every turn
    factory = make_session_factory(engine)
    inside, release = asyncio.Event(), asyncio.Event()
    cleaned: list[str] = []

    async def hold_database() -> None:
        async with factory():
            inside.set()
            await release.wait()

    async def clean_up_when_cancelled() -> None:
        try:
            await asyncio.Event().wait()
        finally:
            for _ in range(20):
                await asyncio.sleep(0)
            cleaned.append("done")
            release.set()

    tasks = [
        asyncio.create_task(hold_database()),
        asyncio.create_task(clean_up_when_cancelled()),
    ]
    await asyncio.wait_for(inside.wait(), BOUND)
    ending = asyncio.create_task(end_tasks(tasks))
    await asyncio.wait({tasks[1]}, timeout=BOUND)
    release.set()
    await asyncio.wait_for(ending, BOUND)
    assert cleaned == ["done"]


async def test_a_task_that_will_not_end_is_logged_at_the_limit(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setattr(stopping, "STOP_LIMIT", 0.0)
    monkeypatch.setattr(stopping, "STOP_STEP", 0.0)
    let_go = asyncio.Event()

    async def ignore_cancels() -> None:
        while not let_go.is_set():
            try:
                await let_go.wait()
            except asyncio.CancelledError:
                continue

    task = asyncio.create_task(ignore_cancels())
    await asyncio.sleep(0)  # it must be running to swallow the cancel
    with caplog.at_level(logging.ERROR, logger="chief.persistence.stopping"):
        await asyncio.wait_for(end_tasks([task]), BOUND)
    assert not task.done()
    assert "ignore_cancels" in caplog.text
    let_go.set()
    await task


async def test_finishing_waits_for_a_task_and_cancels_it_only_at_the_limit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    done: list[str] = []

    async def send() -> None:
        await asyncio.sleep(0)
        done.append("sent")

    await asyncio.wait_for(finish_tasks({asyncio.create_task(send())}), BOUND)
    assert done == ["sent"]
    await finish_tasks(set())

    monkeypatch.setattr(stopping, "STOP_LIMIT", 0.0)
    stuck = asyncio.create_task(asyncio.Event().wait())
    await asyncio.wait_for(finish_tasks({stuck}), BOUND)
    await asyncio.wait({stuck}, timeout=BOUND)
    assert stuck.cancelled()
