"""A ``restart`` call through the real daemon reboots, and does nothing else.

The real ``amain`` runs the real tool, gate, session and controller; only the
model provider and the exec itself are faked.
"""

import asyncio
import json
import os
import signal
import subprocess
from pathlib import Path
from typing import Any

import pytest
from sse_starlette.sse import AppStatus

from chief import entrypoint, handover
from chief.boot import app as boot_app
from chief.home import code_dir
from chief.restart import controller, give_way
from tests.boot.test_app import read_finals, send_frame
from tests.boot.test_chief_home_boot import _connect, _free_port, _write
from tests.fakes import FakeProvider, text_turn, tool_turn


def _checkout_state() -> tuple[str, str]:
    def git(*args: str) -> str:
        return subprocess.run(
            ["git", *args], cwd=code_dir(), capture_output=True, text=True, check=True
        ).stdout

    return git("rev-parse", "HEAD"), git("status", "--porcelain")


def _is_git_in(repo: Path, argv: list[str]) -> bool:
    """Whether ``argv`` runs git in ``repo``, behind a sandbox wrapper or not."""
    at = next((i for i, arg in enumerate(argv) if Path(arg).name == "git"), None)
    return at is not None and argv[at + 1 : at + 3] == ["-C", str(repo.resolve())]


async def test_restart_reboots_without_committing_or_checking(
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
        f'web_port: {_free_port()}\ngate:\n  approved: ["restart"]\n',
    )
    provider = FakeProvider(
        [tool_turn("restart", {"reason": "e2e"}), text_turn("back soon")]
    )
    build = boot_app.build_app

    async def build_with_fake(config: Any) -> boot_app.App:
        return await build(config, provider=provider)

    monkeypatch.setattr(boot_app, "build_app", build_with_fake)
    execs: list[bool] = []
    monkeypatch.setattr(controller, "restart_daemon", lambda: execs.append(True))
    spawned: list[list[str]] = []

    class SpyPopen(subprocess.Popen):  # type: ignore[type-arg]
        def __init__(self, args: Any, *rest: Any, **kwargs: Any) -> None:
            argv = [args] if isinstance(args, str | bytes) else args
            # The daemon spawns git by its absolute path; compare by name.
            spawned.append([Path(str(argv[0])).name, *map(str, argv[1:])])
            super().__init__(args, *rest, **kwargs)

    # The SIGTERM below latches this process-wide flag, which would end every
    # later SSE response; monkeypatch puts it back.
    monkeypatch.setattr(AppStatus, "should_exit", False)
    before = _checkout_state()
    monkeypatch.setattr(subprocess, "Popen", SpyPopen)

    daemon = asyncio.create_task(entrypoint.amain())
    streams = await _connect(sock_path, daemon)
    try:
        send_frame(streams, "reload")
        (final,) = await read_finals(streams, 1)
        assert final["text"] == "back soon"
        for _ in range(250):
            if execs:
                break
            await asyncio.sleep(0.02)
    finally:
        streams[1].close()
        os.kill(os.getpid(), signal.SIGTERM)
        await asyncio.wait_for(daemon, 10)

    assert execs == [True]
    # The instance repo commits on restart (slice 360); the code checkout never does.
    code = [a for a in spawned if not _is_git_in(home, a)]
    assert not [a for a in code if {"pytest", "mypy", "commit"} & set(a)]
    assert any("commit" in a for a in spawned if _is_git_in(home, a))
    notice = json.loads((home / "data/state/restart_notice.json").read_text())
    assert notice["reason"] == "e2e"
    assert _checkout_state() == before


@pytest.mark.parametrize("job", [handover.BOOT, handover.DESKTOP])
async def test_chief_restarts_once_its_desktop_opens(
    job: str, tmp_path: Path, sock_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Which hands it over: the restarted process waits while that job runs."""
    home = tmp_path / "home"
    monkeypatch.setenv("CHIEF_HOME", str(home))
    monkeypatch.setenv(handover.JOB_ENV, job)
    for name in ("CHIEF_WEB_PASSWORD", "OPENROUTER_API_KEY", "TYPESAFE_API_KEY"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.chdir(tmp_path)  # amain moves into CHIEF_HOME; this moves back
    _write(
        home / "config.yaml",
        f"models:\n  default: test-model\nsocket_path: {sock_path}\n"
        f"web_port: {_free_port()}\n",
    )
    build = boot_app.build_app

    async def build_with_fake(config: Any) -> boot_app.App:
        return await build(config, provider=FakeProvider([]))

    monkeypatch.setattr(boot_app, "build_app", build_with_fake)
    monkeypatch.setattr(give_way, "POLL_SECONDS", 0.02)
    monkeypatch.setattr(AppStatus, "should_exit", False)
    execs: list[bool] = []
    monkeypatch.setattr(controller, "restart_daemon", lambda: execs.append(True))
    opened: list[bool] = []
    monkeypatch.setattr(handover, "desktop_job_runs", lambda: bool(opened))

    daemon = asyncio.create_task(entrypoint.amain())
    streams = await _connect(sock_path, daemon)
    try:
        await asyncio.sleep(0.3)
        assert not execs
        opened.append(True)
        (home / handover.WAITING).touch()
        await asyncio.sleep(0.3)
        assert bool(execs) is (job == handover.BOOT)
    finally:
        streams[1].close()
        os.kill(os.getpid(), signal.SIGTERM)
        await asyncio.wait_for(daemon, 10)
