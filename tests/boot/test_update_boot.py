"""The real ``amain`` settles a pending update: healthy keeps it, broken reverts."""

import asyncio
import contextlib
import json
import os
import signal
import sqlite3
from pathlib import Path
from typing import Any

import pytest
from sse_starlette.sse import AppStatus

from chief import entrypoint
from chief.boot import app as boot_app
from chief.boot import persistence as boot_persistence
from chief.daemon import App
from chief.handover import LOCK
from chief.install import update_guard
from chief.install.update import update
from chief.instance_lock import acquire_instance_lock
from chief.persistence import steps
from chief.persistence.db import SchemaDrift, init_schema, make_engine
from tests.boot.test_chief_home_boot import _connect, _free_port, _write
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


def _switch_to_new_release(box: Path, upstream: Path) -> tuple[str, str]:
    """Move the box from v0.3.0 to v0.4.0; return both commits."""
    previous = _head(box)
    release = _release(upstream, "0.4.0", upstream / "README.md", "four\n")
    assert (
        update(repo_dir=box, source=str(upstream), say=lambda _: None, sync=SyncSpy())
        == 0
    )
    return previous, release


async def test_a_boot_that_comes_up_clears_the_marker_and_keeps_the_code(
    home: Path,
    sock_path: Path,
    box: Path,
    upstream: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _, release = _switch_to_new_release(box, upstream)
    marker = update_guard.marker_path(box)
    build = boot_app.build_app

    async def build_with_fake(config: Any) -> boot_app.App:
        return await build(config, provider=FakeProvider([]))

    monkeypatch.setattr(boot_app, "build_app", build_with_fake)
    monkeypatch.setattr(entrypoint, "code_dir", lambda: box)
    monkeypatch.setattr(entrypoint, "restart_daemon", lambda: pytest.fail("restarted"))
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
    assert _head(box) == release


class _Exec(Exception):
    """Stands in for the exec, which never returns."""


async def test_a_release_that_cannot_boot_is_reverted_on_the_next_boot(
    home: Path,
    box: Path,
    upstream: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    previous, _ = _switch_to_new_release(box, upstream)
    marker = update_guard.marker_path(box)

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
    update_guard.mark_healthy(home, box)  # cancels the first boot's timer


async def test_a_job_waiting_its_turn_is_no_failed_boot_of_a_release(
    home: Path, box: Path, upstream: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The desktop's job may start while the other boots a new release."""
    _switch_to_new_release(box, upstream)
    monkeypatch.setattr(entrypoint, "code_dir", lambda: box)
    held = acquire_instance_lock(home / LOCK)
    with pytest.raises(SystemExit):
        await entrypoint.amain()
    held.close()
    assert json.loads(update_guard.marker_path(box).read_text())["boots"] == 0


async def test_a_release_that_cannot_read_the_old_database_is_reverted(
    home: Path,
    box: Path,
    upstream: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    previous, _ = _switch_to_new_release(box, upstream)
    db = home / "data/state/chief.db"
    db.parent.mkdir(parents=True)
    with contextlib.closing(sqlite3.connect(db)) as conn:
        conn.execute("CREATE TABLE peer_messages (id VARCHAR PRIMARY KEY)")

    def exec_again() -> None:
        raise _Exec

    monkeypatch.setattr(entrypoint, "code_dir", lambda: box)
    monkeypatch.setattr(entrypoint, "sync_deps", SyncSpy())
    monkeypatch.setattr(entrypoint, "restart_daemon", exec_again)

    with pytest.raises(SchemaDrift, match=r"peer_messages\.text"):
        await entrypoint.amain()
    with pytest.raises(_Exec):
        await entrypoint.amain()

    assert _head(box) == previous
    update_guard.mark_healthy(home, box)  # cancels the first boot's timer


async def test_a_release_that_fails_after_upgrading_is_reverted_with_the_old_database(
    home: Path,
    box: Path,
    upstream: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    previous, _ = _switch_to_new_release(box, upstream)
    db = home / "data/state/chief.db"
    engine = make_engine(db)
    await init_schema(engine)  # as the previous release left it
    await engine.dispose()
    rows = "SELECT cost FROM spend"
    with contextlib.closing(sqlite3.connect(db)) as conn:
        conn.execute("INSERT INTO spend VALUES (1, 't', 0.5, NULL, '2026-01-01')")
        conn.commit()

    def rename(conn: Any) -> None:
        conn.exec_driver_sql("ALTER TABLE spend RENAME TO costs")

    async def breaks(_app: App) -> None:
        raise ValueError("the boot broke later")

    def exec_again() -> None:
        raise _Exec

    before = steps.STEPS[-1][0]
    monkeypatch.setattr(steps, "STEPS", [*steps.STEPS, (before + 1, rename)])
    monkeypatch.setattr(App, "start", breaks)
    monkeypatch.setattr(entrypoint, "code_dir", lambda: box)
    monkeypatch.setattr(boot_persistence, "code_dir", lambda: box)
    monkeypatch.setattr(entrypoint, "sync_deps", SyncSpy())
    monkeypatch.setattr(entrypoint, "restart_daemon", exec_again)

    with pytest.raises(ValueError, match="broke later"):
        await entrypoint.amain()
    with contextlib.closing(sqlite3.connect(db)) as conn:
        assert conn.execute("SELECT cost FROM costs").fetchall() == [(0.5,)]
    with pytest.raises(_Exec):
        await entrypoint.amain()

    assert _head(box) == previous
    with contextlib.closing(sqlite3.connect(db)) as conn:
        assert conn.execute(rows).fetchall() == [(0.5,)]
        assert conn.execute("PRAGMA user_version").fetchone() == (before,)
    update_guard.mark_healthy(home, box)  # cancels the first boot's timer
