"""Stopping the daemon ends every background task before the database closes.

A call cut off inside the database leaves its read lock behind until it is garbage
collected, and that locks the next boot out. So a started call ends first.
"""

import asyncio
import contextlib
import sqlite3
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from chief import entrypoint, stale_copies
from chief.adapters.base import OWNER, Message
from chief.boot import app as boot_app
from chief.persistence.models import SessionRow
from chief.restart import dropped_cards
from tests.boot.test_app import make_config
from tests.boot.test_chief_home_boot import _daemon_up
from tests.boot.test_stop_turns import BOUND, boot, ended
from tests.fakes import FakeProvider

THREAD = "cli:home"


class HeldWrite:
    """A write that sits open in the database until it is let go."""

    def __init__(self) -> None:
        self.started = asyncio.Event()
        self.release = asyncio.Event()
        self.order: list[str] = []

    async def run(self, app: boot_app.App) -> None:
        async with app.store._factory() as db:
            db.add(SessionRow(thread_key="held", channel="web"))
            await db.flush()
            self.started.set()
            await self.release.wait()
            await db.commit()
        self.order.append("saved")

    def note_close(self, app: boot_app.App, monkeypatch: pytest.MonkeyPatch) -> None:
        """Note when ``app`` closes its database."""
        engine = app.engine

        class Noted:
            async def dispose(_self) -> None:
                self.order.append("closed")
                await engine.dispose()

        monkeypatch.setattr(app, "engine", Noted())

    def release_after(
        self, owner: object, name: str, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Let the write go on just after the stop calls ``owner.name``."""
        real: Callable[[], Any] = getattr(owner, name)

        def called() -> Any:
            asyncio.get_running_loop().call_soon(self.release.set)
            return real()

        monkeypatch.setattr(owner, name, called)


@pytest.mark.parametrize(
    ("owner", "name"),
    [
        (stale_copies, "report_texting_chats"),
        (dropped_cards, "tell_dropped"),
        (entrypoint, "report_restart"),
    ],
)
async def test_a_stop_finishes_the_write_a_boot_task_has_begun(
    owner: object,
    name: str,
    tmp_path: Path,
    sock_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    write = HeldWrite()
    booted: asyncio.Future[boot_app.App] = asyncio.get_running_loop().create_future()

    async def held(*args: object, **kwargs: object) -> None:
        await write.run(await booted)

    async def stop_while_it_writes(app: boot_app.App) -> None:
        booted.set_result(app)
        await asyncio.wait_for(write.started.wait(), BOUND)
        write.note_close(app, monkeypatch)
        # The first thing a stop does, before it cancels anything.
        write.release_after(app.cards.approvals, "begin_stop", monkeypatch)

    monkeypatch.setattr(owner, name, held)
    home = tmp_path / "home"
    await _daemon_up(home, sock_path, tmp_path, monkeypatch, stop_while_it_writes)

    assert write.order == ["saved", "closed"]
    with contextlib.closing(sqlite3.connect(home / "data/state/chief.db")) as db:
        found = db.execute("SELECT 1 FROM sessions WHERE thread_key = 'held'")
        assert found.fetchone() is not None


async def test_a_stop_ends_the_packing_of_the_history(
    tmp_path: Path, sock_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    order: list[str] = []

    async def pack_forever(app: boot_app.App) -> None:
        try:
            await asyncio.Event().wait()
        finally:
            order.append("ended")

    monkeypatch.setattr(entrypoint, "_pack_history", pack_forever)
    await _daemon_up(tmp_path / "home", sock_path, tmp_path, monkeypatch)
    assert order == ["ended"]


async def test_a_stop_waits_for_a_message_that_has_no_turn_yet(
    tmp_path: Path, sock_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    app, _ = await boot(make_config(tmp_path, sock_path), FakeProvider([]))
    write = HeldWrite()

    async def look_up(thread_key: str) -> None:
        await write.run(app)

    monkeypatch.setattr(app.dispatcher._manager.squads, "typing_refusal", look_up)
    write.note_close(app, monkeypatch)
    # The web page's sends run in tasks that nothing else ends.
    write.release_after(app.socket_adapter, "stop", monkeypatch)
    sent = asyncio.create_task(app.dispatcher.handle(Message("cli", OWNER, THREAD, "")))
    await asyncio.wait_for(write.started.wait(), BOUND)

    await asyncio.wait_for(app.stop(), BOUND)
    assert write.order == ["saved", "closed"]
    await ended(sent)


async def test_a_stop_finishes_telling_the_owner_an_answer_was_refused(
    tmp_path: Path, sock_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    app, _ = await boot(make_config(tmp_path, sock_path), FakeProvider([]))
    write = HeldWrite()

    async def keep_notice(channel: str, thread_key: str, text: str) -> None:
        await write.run(app)

    async def shown(card: object) -> None:
        return None

    monkeypatch.setattr(app.dispatcher, "keep_notice", keep_notice)
    write.note_close(app, monkeypatch)
    write.release_after(app.socket_adapter, "stop", monkeypatch)
    broker = app.cards.approvals
    card = await broker.park(THREAD, lambda number: f"approve #{number}", shown)
    broker.begin_stop()
    app.dispatcher.resolve_approval(Message("cli", OWNER, THREAD, f"yes {card.id}"))
    await asyncio.wait_for(write.started.wait(), BOUND)

    await asyncio.wait_for(app.stop(), BOUND)
    assert write.order == ["saved", "closed"]


async def test_a_stop_ends_what_waits_for_an_open_card(
    tmp_path: Path, sock_path: Path
) -> None:
    app, _ = await boot(make_config(tmp_path, sock_path), FakeProvider([]))

    async def wait_for_an_answer() -> None:
        await asyncio.Event().wait()

    waiting = asyncio.create_task(wait_for_an_answer())
    app.cards.approvals.follow(waiting)

    await asyncio.wait_for(app.stop(), BOUND)
    assert waiting.cancelled()
