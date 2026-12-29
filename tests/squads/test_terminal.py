"""``chief squad`` and ``chief session`` typed in a shell, against a running daemon.

Each test runs the installed launcher the way a shell does: the real ``uv`` runs
the checkout's CLI, which talks to the daemon over its socket.
"""

import asyncio
import json
import os
import shutil
from pathlib import Path

from chief.home import code_dir
from chief.install.launcher import BODY_SOURCE, refresh_launcher
from chief.persistence.state_dir import state_dir
from chief.restart.inflight import InflightLog
from tests.fakes import FakeProvider, text_turn
from tests.peers.test_peers import Ticks, running, said

REPO = code_dir()
CURRENT = BODY_SOURCE.read_text()
# The launcher from before `squad` and `session` existed.
OLD = CURRENT.replace("|squad|session)", ")")


def _launcher(tmp_path: Path, body: str) -> Path:
    """Write the launcher where a box keeps it, with a header as install.sh does."""
    uv = shutil.which("uv")
    assert uv is not None, "the launcher runs uv"
    path = tmp_path / "home" / ".local" / "bin" / "chief"
    path.parent.mkdir(parents=True)
    header = (
        f'#!/usr/bin/env bash\nset -euo pipefail\nREPO_DIR="{REPO}"\nUV_BIN="{uv}"\n'
    )
    path.write_text(header + body)
    path.chmod(0o755)
    return path


def _env(tmp_path: Path, sock_path: Path) -> dict[str, str]:
    """A shell's environment: its own home, so the owner's launcher is out of reach."""
    return {
        "PATH": os.environ["PATH"],
        "HOME": str(tmp_path / "home"),
        "CHIEF_HOME": str(tmp_path / "instance"),
        "CHIEF_SOCKET_PATH": str(sock_path),
    }


async def _chief(
    launcher: Path, env: dict[str, str], *args: str
) -> tuple[int | None, str, str]:
    """Run ``chief <args>`` and return its exit code, stdout and stderr."""
    proc = await asyncio.create_subprocess_exec(
        "bash",
        str(launcher),
        *args,
        env=env,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    out, err = await asyncio.wait_for(proc.communicate(), timeout=120)
    return proc.returncode, out.decode(), err.decode()


async def test_an_old_launcher_gains_squad_once_refreshed(
    tmp_path: Path, sock_path: Path
) -> None:
    launcher = _launcher(tmp_path, OLD)
    env = _env(tmp_path, sock_path)
    code, _, err = await _chief(launcher, env, "squad", "list")
    assert code == 2 and "unknown command: squad" in err

    assert refresh_launcher(launcher)
    async with running(tmp_path, sock_path, FakeProvider([])):
        code, out, err = await _chief(
            launcher, env, "squad", "new", "site", "--leader", "lead", "--members", "a"
        )

    assert (code, err) == (0, "")
    assert "squad site created" in out


async def test_squad_list_json_is_only_json_on_stdout(
    tmp_path: Path, sock_path: Path
) -> None:
    launcher = _launcher(tmp_path, CURRENT)
    env = _env(tmp_path, sock_path)
    async with running(tmp_path, sock_path, FakeProvider([])) as (app, _device, _web):
        await _chief(launcher, env, "squad", "new", "site", "--leader", "lead")
        code, out, err = await _chief(launcher, env, "squad", "list", "--json")
        rows = await app.store.list_sessions()

    assert (code, err) == (0, "")
    assert [squad["name"] for squad in json.loads(out)] == ["site"]
    # A command's per-process job thread is only a socket key, never a session.
    assert not [row for row in rows if row["thread"].startswith("command-job-")]


async def test_session_new_in_a_squad_joins_it(tmp_path: Path, sock_path: Path) -> None:
    launcher = _launcher(tmp_path, CURRENT)
    env = _env(tmp_path, sock_path)
    async with running(tmp_path, sock_path, FakeProvider([])):
        await _chief(launcher, env, "squad", "new", "site", "--leader", "lead")
        code, out, err = await _chief(
            launcher,
            env,
            "session",
            "new",
            "api",
            "--squad",
            "site",
            "--model",
            "test-model",
            "--effort",
            "high",
        )
        _, listed, _ = await _chief(launcher, env, "session", "list", "--json")

    assert (code, err) == (0, "")
    assert out.strip() == "session api created in squad site"
    rows = {row["thread"]: row for row in json.loads(listed)}
    assert rows["web:api"]["squad"] is True


async def test_session_new_in_a_squad_with_a_message_starts_its_turn(
    tmp_path: Path, sock_path: Path
) -> None:
    launcher = _launcher(tmp_path, CURRENT)
    env = _env(tmp_path, sock_path)
    provider = FakeProvider([text_turn("on it")])
    async with running(tmp_path, sock_path, provider) as (app, _device, web):
        await _chief(launcher, env, "squad", "new", "site", "--leader", "lead")
        ticks = Ticks(app)
        code, out, err = await _chief(
            launcher,
            env,
            "session",
            "new",
            "api",
            "--squad",
            "site",
            "--model",
            "test-model",
            "--effort",
            "high",
            "--message",
            "start",
        )
        await ticks.wait("web:api")
        _, listed, _ = await _chief(launcher, env, "session", "list", "--json")

    assert (code, err) == (0, "")
    assert out.strip() == (
        "session api created in squad site; its reply will appear in its web chat"
    )
    assert ("web:api", "on it") in said(web)
    rows = {row["thread"]: row for row in json.loads(listed)}
    assert rows["web:api"]["squad"] is True


async def test_session_new_with_a_message_runs_its_turn(
    tmp_path: Path, sock_path: Path
) -> None:
    launcher = _launcher(tmp_path, CURRENT)
    env = _env(tmp_path, sock_path)
    provider = FakeProvider([text_turn("hello back")])
    async with running(tmp_path, sock_path, provider) as (app, _device, web):
        ticks = Ticks(app)
        code, out, err = await _chief(
            launcher, env, "session", "new", "notes", "--message", "hi there"
        )
        await ticks.wait("web:notes")

    assert (code, err) == (0, "")
    assert "session notes created" in out
    assert ("web:notes", "hello back") in said(web)


async def test_a_session_turn_still_running_at_shutdown_is_kept_for_the_next_boot(
    tmp_path: Path, sock_path: Path
) -> None:
    launcher = _launcher(tmp_path, CURRENT)
    env = _env(tmp_path, sock_path)
    provider = FakeProvider([text_turn("late")])
    provider.gate = asyncio.Event()  # the turn never finishes before shutdown
    async with running(tmp_path, sock_path, provider):
        await _chief(launcher, env, "session", "new", "slow", "--message", "hi")
        await asyncio.wait_for(provider.entered.wait(), timeout=5)
    # A turn that was not cancelled would now run into the closed store and lose
    # its message; a cancelled one keeps its record for the next boot.
    provider.gate.set()
    await asyncio.sleep(0.1)
    leftovers = InflightLog(state_dir(tmp_path / "chief.db")).take_interrupted()
    assert [i.thread_key for i in leftovers] == ["web:slow"]


async def test_names_and_messages_arrive_intact(
    tmp_path: Path, sock_path: Path
) -> None:
    launcher = _launcher(tmp_path, CURRENT)
    env = _env(tmp_path, sock_path)
    text = 'say "hi" -- now\nand a second line ' + "x" * 70_000
    provider = FakeProvider([text_turn("ok")])
    async with running(tmp_path, sock_path, provider):
        code, _, err = await _chief(
            launcher, env, "session", "new", "two words", "--message", text
        )
        await asyncio.wait_for(provider.entered.wait(), timeout=5)

    assert (code, err) == (0, "")
    # A turn prefixes its user message with a "--- turn N ---" line.
    users = [m["content"] for m in provider.calls[0] if m["role"] == "user"]
    assert users[-1].endswith(text)


async def test_a_refusal_exits_non_zero_with_the_reason_on_stderr(
    tmp_path: Path, sock_path: Path
) -> None:
    launcher = _launcher(tmp_path, CURRENT)
    env = _env(tmp_path, sock_path)
    async with running(tmp_path, sock_path, FakeProvider([])):
        code, out, err = await _chief(launcher, env, "session", "delete", "main")

    assert code == 1
    assert out == ""
    assert "Main can never be deleted" in err


async def test_with_no_daemon_the_launcher_says_it_cant_reach_it(
    tmp_path: Path, sock_path: Path
) -> None:
    launcher = _launcher(tmp_path, CURRENT)
    code, out, err = await _chief(launcher, _env(tmp_path, sock_path), "squad", "list")

    assert code == 1
    assert out == ""
    assert "can't reach daemon" in err
