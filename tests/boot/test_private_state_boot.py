"""Chief keeps its own state in its private folder.

The real ``amain`` runs; only the model, Messages, the release list and the exec are
faked.
"""

import asyncio
import json
import os
import signal
import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import pytest
from sse_starlette.sse import AppStatus

from chief import entrypoint
from chief.boot import app as boot_app
from chief.boot.walls import prepare_hidden, prepare_read_only
from chief.config import load_config
from chief.install import releases, updatecheck
from chief.restart import controller
from chief.subagents.pool import SubagentPool
from tests.adapters.test_imessage import OWNER, FakeStore
from tests.boot.test_app import Streams, read_finals, send_frame
from tests.boot.test_chief_home_boot import _connect, _free_port, _write
from tests.boot.test_imessage_approvals_boot import fake_messages, until
from tests.fakes import FakeProvider, text_turn, tool_turn

#: What chief may write where its shell can write too, each with the reason. A
#: file of chief's own does not belong here: put it in the private folder.
ALLOWED = {
    "skills/": "core's skills, seeded for chief to edit",
    "agents/": "core's agents, seeded the same way",
    "data/memory/Soul.md": "the starter Soul, seeded once for chief to edit",
    "data/contacts.yaml": "the roster chief and its owner write; chats need it",
    "data/attachments/": "the owner's photos, which chats open",
    "data/chief.log": "the log, which the service's launcher opens",
    "data/chief.sock": "the socket, or its placeholder, which the shell can't use",
    "data/chief.db": "a link into the private folder, for a revert",
    "data/inflight_turns.json": "the same",
}
_REAL_BUILD_APP = boot_app.build_app
_REAL_UPDATE_NOTICE = updatecheck.session_start_notice


def _instance(
    tmp_path: Path, sock_path: Path, monkeypatch: pytest.MonkeyPatch
) -> tuple[Path, FakeStore]:
    home = tmp_path / "home"
    store, _ = fake_messages(tmp_path, monkeypatch)
    monkeypatch.setenv("CHIEF_HOME", str(home))
    for name in ("CHIEF_WEB_PASSWORD", "OPENROUTER_API_KEY", "TYPESAFE_API_KEY"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.chdir(tmp_path)  # amain moves into CHIEF_HOME; this moves back
    _write(
        home / "config.yaml",
        f"models:\n  default: test-model\nsocket_path: {sock_path}\n"
        f"web_port: {_free_port()}\ngate:\n  approved: [restart]\n"
        "shell:\n  sandbox: false\n"
        f"imessage:\n  enabled: true\n  owner_handles: ['{OWNER}']\n"
        f"  db_path: {store.path}\n  poll_seconds: 0.05\n",
    )
    monkeypatch.setattr(AppStatus, "should_exit", False)
    return home, store


@asynccontextmanager
async def _daemon(
    sock_path: Path, monkeypatch: pytest.MonkeyPatch, provider: FakeProvider
) -> AsyncIterator[tuple[boot_app.App, Streams]]:
    booted: list[boot_app.App] = []

    async def build_with_fake(config: Any) -> boot_app.App:
        booted.append(await _REAL_BUILD_APP(config, provider=provider))
        return booted[-1]

    monkeypatch.setattr(boot_app, "build_app", build_with_fake)
    daemon = asyncio.create_task(entrypoint.amain())
    streams = await _connect(sock_path, daemon)
    try:
        yield booted[0], streams
    finally:
        streams[1].close()
        os.kill(os.getpid(), signal.SIGTERM)
        await asyncio.wait_for(daemon, 10)


def _shell_writable(home: Path) -> list[str]:
    """Every file under the instance that no wall covers and no entry allows."""
    files = [
        Path(folder) / name
        for folder, folders, names in os.walk(home)
        for name in (*names, *(f for f in folders if (Path(folder) / f).is_symlink()))
    ]
    config = load_config(home / "config.yaml")
    walls = (*prepare_read_only(config, home), *prepare_hidden(config, home))
    found = []
    for path in files:
        if any(path.is_relative_to(wall) for wall in walls):
            continue
        name = path.relative_to(home).as_posix()
        if not any(
            name == a or a.endswith("/") and name.startswith(a) for a in ALLOWED
        ):
            found.append(name)
    return found


async def test_chief_writes_no_state_of_its_own_where_the_shell_can(
    tmp_path: Path, sock_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home, store = _instance(tmp_path, sock_path, monkeypatch)
    state = home / "data" / "state"
    newer = releases.Release(releases.Version(99, 0, 0), "0" * 40)
    monkeypatch.setattr(releases, "remote_releases", lambda source: [newer])
    monkeypatch.setattr("chief.boot.hooks.session_start_notice", _REAL_UPDATE_NOTICE)
    entry = {"parent_key": "t1", "parent_channel": "cli", "text": "your helper died"}
    monkeypatch.setattr(SubagentPool, "snapshot_for_restart", lambda self: [entry])
    execs: list[bool] = []
    monkeypatch.setattr(controller, "restart_daemon", lambda: execs.append(True))

    provider = FakeProvider(
        [text_turn("hi"), tool_turn("restart", {"reason": "x"}), text_turn("soon")]
    )
    async with _daemon(sock_path, monkeypatch, provider) as (_, streams):
        send_frame(streams, "hello")
        await read_finals(streams, 1)
        await until((state / "update_status.json").is_file)
        send_frame(streams, "restart")
        await read_finals(streams, 1)
        await until(lambda: bool(execs))

    written = {p.name for p in state.iterdir()}
    assert {"restart_notice.json", "subagent_notices.json"} <= written
    assert _shell_writable(home) == []

    # The notices can take one turn or two, beside the one for the text.
    provider = FakeProvider([text_turn("ok")] * 3)
    async with _daemon(sock_path, monkeypatch, provider):
        store.add_message(OWNER, "hello", chat=OWNER)
        await until(lambda: len(provider.calls) >= 2)

    written = {p.name for p in state.iterdir()}
    assert {"imessage_cursor", "shell-sandbox-status", "update_status.json"} <= written
    assert _shell_writable(home) == []


async def test_an_upgrade_reads_on_from_what_the_older_release_left(
    tmp_path: Path, sock_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home, store = _instance(tmp_path, sock_path, monkeypatch)
    store.add_message(OWNER, "answered already", chat=OWNER)
    store.add_message(OWNER, "still waiting", chat=OWNER)
    _write(home / "data/imessage_cursor", "1")
    _write(
        home / "data/restart_notice.json",
        json.dumps(
            {"channel": "web", "thread_key": "web:main", "written_at": time.time()}
        ),
    )
    provider = FakeProvider([text_turn("answer")])
    history: list[dict[str, Any]] = []

    async with _daemon(sock_path, monkeypatch, provider) as (app, _):

        async def told() -> None:
            while not any("restart success" in str(m) for m in history):
                history[:] = await app.store.load("web:main")
                await asyncio.sleep(0.02)

        await until(lambda: bool(provider.calls))
        await asyncio.wait_for(told(), 5)

    sent = json.dumps(provider.calls[0])
    assert "still waiting" in sent and "answered already" not in sent
    assert not (home / "data/imessage_cursor").exists()
    assert (home / "data/state/imessage_cursor").read_text() == "2"
    assert not (home / "data/restart_notice.json").exists()
