"""The real ``amain`` settles a pending update: healthy keeps it, broken reverts."""

import asyncio
import json
import os
import signal
from pathlib import Path
from typing import Any

import pytest
from sse_starlette.sse import AppStatus

from chief import entrypoint
from chief.boot import app as boot_app
from chief.install import update_guard
from chief.install.update import update
from tests.boot.test_chief_home_boot import _connect, _free_port, _notice, _write
from tests.boot.test_restart_boot import _checkout_state
from tests.fakes import FakeProvider
from tests.install.test_update import SyncSpy, _head, _release, box, upstream

__all__ = ["box", "upstream"]  # fixtures, borrowed from the update tests


@pytest.fixture
def home(tmp_path: Path, sock_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    home = tmp_path / "home"
    monkeypatch.setenv("CHIEF_HOME", str(home))
    for name in ("CHIEF_WEB_PASSWORD", "OPENROUTER_API_KEY", "TYPESAFE_API_KEY"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.chdir(tmp_path)  # amain moves into CHIEF_HOME; this moves back
    _write(
        home / "config.yaml",
        f"models:\n  default: test-model\nsocket_path: {sock_path}\n"
        f"web_port: {_free_port()}\n",
    )
    return home


async def test_a_boot_that_comes_up_clears_the_marker_and_keeps_the_code(
    home: Path, sock_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    marker = home / update_guard.PENDING_PATH
    before = _checkout_state()
    update_guard.write_pending(
        marker,
        update_guard.PendingUpdate("0" * 40, "v0.0.1", "v0.0.2", before[0].strip()),
    )
    build = boot_app.build_app

    async def build_with_fake(config: Any) -> boot_app.App:
        return await build(config, provider=FakeProvider([]))

    monkeypatch.setattr(boot_app, "build_app", build_with_fake)
    # No background call to the real release source.
    monkeypatch.setattr(
        "chief.boot.hooks.session_start_notice",
        lambda repo_dir, *, source, status_path: _notice([], repo_dir, status_path),
    )
    # The SIGTERM below latches this process-wide flag, which would end every
    # later SSE response; monkeypatch puts it back.
    monkeypatch.setattr(AppStatus, "should_exit", False)

    daemon = asyncio.create_task(entrypoint.amain())
    streams = await _connect(sock_path, daemon)
    try:
        for _ in range(250):
            if not marker.exists():
                break
            await asyncio.sleep(0.02)
    finally:
        streams[1].close()
        os.kill(os.getpid(), signal.SIGTERM)
        await asyncio.wait_for(daemon, 10)

    assert not marker.exists()
    assert _checkout_state() == before


class _Exec(Exception):
    """Stands in for the exec, which never returns."""


async def test_a_release_that_cannot_boot_is_reverted_on_the_next_boot(
    home: Path,
    box: Path,
    upstream: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    previous = _head(box)
    _release(upstream, "0.4.0", upstream / "README.md", "four\n")
    marker = home / update_guard.PENDING_PATH
    assert (
        update(
            repo_dir=box,
            source=str(upstream),
            pending_path=marker,
            say=lambda _: None,
            sync=SyncSpy(),
        )
        == 0
    )

    async def broken_build(config: Any) -> boot_app.App:
        raise RuntimeError("the release is broken")

    def exec_again() -> None:
        raise _Exec

    monkeypatch.setattr(boot_app, "build_app", broken_build)
    monkeypatch.setattr(entrypoint, "code_dir", lambda: box)
    monkeypatch.setattr(entrypoint, "sync_deps", SyncSpy())
    monkeypatch.setattr(entrypoint, "restart_daemon", exec_again)

    with pytest.raises(RuntimeError, match="broken"):
        await entrypoint.amain()
    assert json.loads(marker.read_text())["boots"] == 1
    with pytest.raises(_Exec):
        await entrypoint.amain()

    assert _head(box) == previous
    assert not marker.exists()
    update_guard.mark_healthy(home)  # cancels the first boot's timer
