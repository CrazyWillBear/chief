"""The daemon boots from an instance outside the checkout (#357).

The real ``amain`` runs with ``CHIEF_HOME`` in a temp dir and the cwd somewhere
else; only the model provider is faked.
"""

import asyncio
import json
import os
import signal
import socket
from pathlib import Path
from typing import Any

import pytest
from sse_starlette.sse import AppStatus

from chief import entrypoint
from chief.boot import app as boot_app
from chief.home import code_dir
from tests.boot.test_app import Streams, read_finals, send_frame
from tests.fakes import FakeProvider, text_turn


def _free_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port: int = probe.getsockname()[1]
    return port


def _write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)


def _notice(checked: list[tuple[Path, Path]], repo_dir: Path, status_path: Path) -> Any:
    checked.append((repo_dir, status_path))

    async def hook(turn: object) -> None:
        return None

    return hook


async def _connect(path: Path, daemon: "asyncio.Task[None]") -> Streams:
    for _ in range(500):
        if daemon.done():
            daemon.result()
        try:
            return await asyncio.open_unix_connection(str(path))
        except OSError:
            await asyncio.sleep(0.02)
    raise AssertionError("the daemon never opened its socket")


async def test_the_daemon_boots_from_chief_home(
    tmp_path: Path, sock_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home, elsewhere = tmp_path / "home", tmp_path / "elsewhere"
    elsewhere.mkdir()
    monkeypatch.setenv("CHIEF_HOME", str(home))
    for name in ("CHIEF_WEB_PASSWORD", "OPENROUTER_API_KEY", "TYPESAFE_API_KEY"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.chdir(elsewhere)
    _write(
        home / "config.yaml",
        f"models:\n  default: test-model\nsocket_path: {sock_path}\n"
        f"web_port: {_free_port()}\nmax_concurrent_sessions: 3\n",
    )
    _write(home / "secrets/web_password", "from-the-instance\n")
    _write(
        home / "skills/e2e-probe/SKILL.md",
        "---\nname: e2e-probe\ndescription: probe\n---\nbody\n",
    )
    provider = FakeProvider([text_turn("hi")])
    booted: list[boot_app.App] = []
    build = boot_app.build_app

    async def build_with_fake(config: Any) -> boot_app.App:
        booted.append(await build(config, provider=provider))
        return booted[-1]

    monkeypatch.setattr(boot_app, "build_app", build_with_fake)
    checked: list[tuple[Path, Path]] = []
    monkeypatch.setattr(
        "chief.boot.hooks.session_start_notice",
        lambda repo_dir, *, source, status_path: _notice(
            checked, repo_dir, status_path
        ),
    )
    # The SIGTERM below latches this process-wide flag, which would end every
    # later SSE response; monkeypatch puts it back.
    monkeypatch.setattr(AppStatus, "should_exit", False)
    # An older release ran since the last boot of this one.
    note = tmp_path / "note"
    note.touch()
    monkeypatch.setattr(entrypoint, "old_layout_note", lambda repo_dir: note)
    code_before = sorted(code_dir().iterdir())

    daemon = asyncio.create_task(entrypoint.amain())
    streams = await _connect(sock_path, daemon)
    try:
        send_frame(streams, "hello")
        (final,) = await read_finals(streams, 1)
        assert final["text"] == "hi"
    finally:
        streams[1].close()
        os.kill(os.getpid(), signal.SIGTERM)
        await asyncio.wait_for(daemon, 10)

    config = booted[0].config
    assert config.web_password == "from-the-instance"
    assert config.max_concurrent_sessions == 3
    assert (home / "data/state/chief.db").exists()
    assert not note.exists()
    assert (home / "skills/self-edit/SKILL.md").is_file()
    assert (home / "classifiers/injection-screen.md").is_file()
    assert "e2e-probe" in json.dumps(provider.calls[0])
    assert sorted(code_dir().iterdir()) == code_before
    assert not list(elsewhere.iterdir())
    # Git runs in the checkout; its cached verdict belongs to the instance.
    assert checked == [(code_dir(), home / "data/update_status.json")]
