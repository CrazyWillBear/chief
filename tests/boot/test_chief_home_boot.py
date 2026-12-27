"""The daemon boots from an instance outside the checkout (#357).

The real ``amain`` runs with ``CHIEF_HOME`` in a temp dir and the cwd somewhere
else; only the model provider is faked.
"""

import asyncio
import json
import os
import signal
import socket
import subprocess
from collections.abc import Awaitable, Callable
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


#: The real functions, captured before any test patches them: a test may boot twice.
_REAL_BUILD_APP = boot_app.build_app
_REAL_RESUME = entrypoint.resume_messages
JUDGE = "classifiers/tool-approval.md"
SHIPPED_JUDGE = "packages/auto-tool-approval/classifiers/tool-approval.md"
#: The judge before #426: ALLOW/DENY, and the last version that predates it.
BEFORE_SCORED_JUDGE = "0a02900"


def _judge_at(rev: str) -> bytes:
    shown = subprocess.run(
        ["git", "show", f"{rev}:{SHIPPED_JUDGE}"],
        cwd=code_dir(),
        capture_output=True,
        check=False,
    )
    if shown.returncode:
        pytest.skip(f"{rev} is not in this checkout's history")
    return shown.stdout


async def _daemon_up(
    home: Path,
    sock_path: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    look: Callable[[boot_app.App], Awaitable[None]] | None = None,
) -> None:
    """Boot the real ``amain`` over ``home``, let ``look`` see it, then stop it.

    The stop waits until boot has installed its signal handlers, so the SIGTERM
    never reaches the default handler and kills the test process.
    """
    monkeypatch.setenv("CHIEF_HOME", str(home))
    for name in ("CHIEF_WEB_PASSWORD", "OPENROUTER_API_KEY", "TYPESAFE_API_KEY"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.chdir(tmp_path)
    _write(
        home / "config.yaml",
        f"models:\n  default: test-model\nsocket_path: {sock_path}\n"
        f"web_port: {_free_port()}\nmax_concurrent_sessions: 3\n",
    )
    _write(home / "secrets/web_password", "from-the-instance\n")
    provider = FakeProvider([])
    booted: list[boot_app.App] = []

    async def build_with_fake(config: Any) -> boot_app.App:
        booted.append(await _REAL_BUILD_APP(config, provider=provider))
        return booted[-1]

    monkeypatch.setattr(boot_app, "build_app", build_with_fake)
    monkeypatch.setattr(
        "chief.boot.hooks.session_start_notice",
        lambda repo_dir, *, source, status_path: _notice([], repo_dir, status_path),
    )
    monkeypatch.setattr(entrypoint, "old_layout_note", lambda repo_dir: None)
    monkeypatch.setattr(AppStatus, "should_exit", False)
    ready = asyncio.Event()

    async def resume_then_ready(app: boot_app.App, plan: Any) -> Any:
        ready.set()
        return await _REAL_RESUME(app, plan)

    monkeypatch.setattr(entrypoint, "resume_messages", resume_then_ready)

    daemon = asyncio.create_task(entrypoint.amain())
    waiting = asyncio.create_task(ready.wait())
    done, _ = await asyncio.wait(
        {daemon, waiting}, timeout=60, return_when=asyncio.FIRST_COMPLETED
    )
    waiting.cancel()
    if daemon in done:
        daemon.result()
    assert ready.is_set(), "the daemon never started serving"
    try:
        if look is not None:
            await look(booted[0])
    finally:
        os.kill(os.getpid(), signal.SIGTERM)
        await asyncio.wait_for(daemon, 10)


async def test_an_unedited_older_judge_is_replaced_at_boot(
    tmp_path: Path, sock_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = tmp_path / "home"
    _write(home / "data/installed.yaml", "auto-tool-approval:\n  source: bundled\n")
    (home / JUDGE).parent.mkdir(parents=True)
    (home / JUDGE).write_bytes(_judge_at(BEFORE_SCORED_JUDGE))

    await _daemon_up(home, sock_path, tmp_path, monkeypatch)

    assert (home / JUDGE).read_bytes() == (code_dir() / SHIPPED_JUDGE).read_bytes()


async def test_an_edited_judge_is_left_alone_at_boot(
    tmp_path: Path, sock_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = tmp_path / "home"
    _write(home / "data/installed.yaml", "auto-tool-approval:\n  source: bundled\n")
    _write(home / JUDGE, "the owner's own threshold\n")

    await _daemon_up(home, sock_path, tmp_path, monkeypatch)

    assert (home / JUDGE).read_text() == "the owner's own threshold\n"


async def test_no_registry_entry_leaves_an_old_judge_alone(
    tmp_path: Path, sock_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = tmp_path / "home"
    old = _judge_at(BEFORE_SCORED_JUDGE)
    (home / JUDGE).parent.mkdir(parents=True)
    (home / JUDGE).write_bytes(old)

    await _daemon_up(home, sock_path, tmp_path, monkeypatch)

    assert (home / JUDGE).read_bytes() == old


async def test_an_edited_judge_is_kept_and_the_owner_told_once(
    tmp_path: Path, sock_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = tmp_path / "home"
    _write(home / "data/installed.yaml", "auto-tool-approval:\n  source: bundled\n")
    _write(home / JUDGE, "the owner's own threshold\n")
    told: list[int] = []

    async def count_notices(app: boot_app.App) -> None:
        history = await app.store.load("web:main")
        told.append(
            sum(f"`{JUDGE}` differs from the shipped" in str(m) for m in history)
        )

    await _daemon_up(home, sock_path, tmp_path, monkeypatch, count_notices)
    await _daemon_up(home, sock_path, tmp_path, monkeypatch, count_notices)

    assert told == [1, 1]
    assert (home / JUDGE).read_text() == "the owner's own threshold\n"
    assert (home / "data/stale-copies.json").is_file()
