"""A card still open at a restart is told to its session once, by the next boot.

The real ``amain`` runs three times over one CHIEF_HOME, and only the model
provider is faked. The first card is answered by nobody: it stays open across
the stop, the next boot tells its session, and the card after it keeps its number.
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
from tests.boot.test_app import Streams, read_finals, send_frame
from tests.boot.test_chief_home_boot import _connect, _free_port, _write
from tests.fakes import FakeProvider, text_turn, tool_turn

REAL_BUILD = boot_app.build_app


@contextlib.asynccontextmanager
async def _daemon(
    provider: FakeProvider, sock_path: Path, monkeypatch: pytest.MonkeyPatch
) -> AsyncIterator[Streams]:
    async def build_with_fake(config: Any) -> boot_app.App:
        return await REAL_BUILD(config, provider=provider)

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


async def test_a_card_open_at_restart_is_told_once_and_numbers_go_on(
    tmp_path: Path, sock_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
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
