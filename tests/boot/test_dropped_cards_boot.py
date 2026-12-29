"""A card still open at a restart is told to its session once, by the next boot.

The real ``amain`` runs three times over one CHIEF_HOME, and only the model
provider is faked. The first card is answered by nobody: it stays open across
the stop, the next boot tells its session, and the card after it keeps its number.
A squad member's held call is told the same way, to its leader too.
"""

import asyncio
import contextlib
import json
import os
import signal
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import pytest
from sse_starlette.sse import AppStatus

from chief import entrypoint
from chief.boot import app as boot_app
from chief.gate_held import held_notice
from chief.gate_text import call_text
from chief.provider.base import ToolCall
from chief.tools import ToolContext
from tests.boot.test_app import Streams, read_finals, send_frame
from tests.boot.test_chief_home_boot import _connect, _free_port, _write
from tests.fakes import FakeProvider, text_turn, tool_turn
from tests.peers.test_peers import Ticks, mail_in
from tests.squads.test_held_calls import NOTICED, eventually
from tests.squads.test_lead_daemon import LEADER, MEMBER
from tests.squads.test_squad_cards import form

REAL_BUILD = boot_app.build_app


@contextlib.asynccontextmanager
async def _daemon(
    provider: FakeProvider,
    sock_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    booted: list[boot_app.App] | None = None,
) -> AsyncIterator[Streams]:
    """Run the real ``amain``; the app it builds is appended to ``booted``."""

    async def build_with_fake(config: Any) -> boot_app.App:
        app = await REAL_BUILD(config, provider=provider)
        if booted is not None:
            booted.append(app)
        return app

    monkeypatch.setattr(boot_app, "build_app", build_with_fake)
    daemon = asyncio.create_task(entrypoint.amain())
    streams = await _connect(sock_path, daemon)
    try:
        yield streams
    finally:
        streams[1].close()
        os.kill(os.getpid(), signal.SIGTERM)
        await asyncio.wait_for(daemon, 10)


async def _seen(provider: FakeProvider, needle: str) -> None:
    """Wait until a model call carries ``needle`` in its messages."""
    for _ in range(200):
        if any(needle in json.dumps(call) for call in provider.calls):
            return
        await asyncio.sleep(0.05)
    raise AssertionError(f"no model call saw {needle!r}")


async def _until(streams: Streams, needle: str) -> str:
    """Read finals until one contains ``needle``, and return its text."""
    for _ in range(10):
        (final,) = await read_finals(streams, 1)
        if needle in final["text"]:
            return str(final["text"])
    raise AssertionError(f"no final said {needle!r}")


def _home(tmp_path: Path, sock_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Make an instance that boots can share, and point ``amain`` at it."""
    home = tmp_path / "home"
    monkeypatch.setenv("CHIEF_HOME", str(home))
    for name in ("CHIEF_WEB_PASSWORD", "OPENROUTER_API_KEY", "TYPESAFE_API_KEY"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.chdir(tmp_path)  # amain moves into CHIEF_HOME; this moves back
    _write(
        home / "config.yaml",
        f"models:\n  default: test-model\nsocket_path: {sock_path}\n"
        f"web_port: {_free_port()}\ngate:\n  approved: []\n",
    )
    # The SIGTERM at each stop latches this process-wide flag; monkeypatch resets it.
    monkeypatch.setattr(AppStatus, "should_exit", False)


async def test_a_card_open_at_restart_is_told_once_and_numbers_go_on(
    tmp_path: Path, sock_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _home(tmp_path, sock_path, monkeypatch)
    first = FakeProvider([tool_turn("restart", {"reason": "e2e"})])
    async with _daemon(first, sock_path, monkeypatch) as streams:
        send_frame(streams, "restart, please")
        (card,) = await read_finals(streams, 1)
        assert "#1" in card["text"]

    # Nobody answers card #1. The next boot resumes the cut-off turn, then tells
    # the session once: a model call sees the outcome.
    second = FakeProvider([text_turn("resumed"), text_turn("noted")])
    async with _daemon(second, sock_path, monkeypatch):
        await _seen(second, "restarted #1")

    third = FakeProvider([text_turn("told"), tool_turn("restart", {"reason": "b"})])
    async with _daemon(third, sock_path, monkeypatch) as streams:
        send_frame(streams, "again")
        assert "told" in await _until(streams, "told")
        assert json.dumps(third.calls[0]).count("restarted #1") == 1
        send_frame(streams, "restart, please")
        assert "#2" in await _until(streams, "#2")


async def test_a_real_boot_tells_both_sides_of_a_held_call_left_open_once(
    tmp_path: Path, sock_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _home(tmp_path, sock_path, monkeypatch)
    booted: list[boot_app.App] = []
    call = ToolCall("c", "write_file", {"path": "out.txt", "content": "x"})

    first = FakeProvider([])
    first.route(NOTICED, [text_turn("noted")])
    async with _daemon(first, sock_path, monkeypatch, booted):
        app = booted[-1]
        await form(app)
        ticks = Ticks(app)
        # What the gate does with a member's tripped call, without a judge to trip.
        broker = app.dispatcher._approvals
        assert broker is not None
        card = await broker.park(
            MEMBER,
            lambda number: f"approve #{number}",
            app.cards.sender(ToolContext(MEMBER, "web"), held_notice(call, "leak")),
            call=call_text(call),
        )
        assert card.held and card.shown_in == LEADER
        await ticks.wait(LEADER)

    second = FakeProvider([text_turn("ok") for _ in range(4)])
    async with _daemon(second, sock_path, monkeypatch, booted):
        app = booted[-1]

        async def forgotten() -> bool:  # told, so no later boot repeats it
            return await app.open_cards.left_open() == []

        await eventually(forgotten)
        member = await app.store.load(MEMBER)
        assert sum("restarted #1" in str(m["content"]) for m in member) == 1
        mail = [str(m["content"]) for m in await mail_in(app, LEADER)]
        dropped = "held call #1 by web:a did not run: chief restarted"
        assert sum(dropped in text for text in mail) == 1
