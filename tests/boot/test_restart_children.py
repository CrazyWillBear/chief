"""A restart in place leaves no dead child process behind under chief's pid.

The real daemon runs as a process of its own and really execs itself: python loads
``sitecustomize`` at every start, so it stands in for the model both times.
"""

import asyncio
import os
import signal
import subprocess
import sys
import time
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from pathlib import Path

import yaml

from chief.home import code_dir
from tests.boot.test_app import read_finals, send_frame
from tests.boot.test_chief_home_boot import _free_port, _write
from tests.mcpclient.test_mcp import write_server

#: The first boot also starts a program that chief does not know how to end. Both
#: boots stay off the network and off a real pending update, like every test here.
STAND_IN = """
import os, subprocess
from pathlib import Path
from chief.agent.windows import WindowResolver
from chief.boot import app, hooks
from chief.install import update_guard
from tests.fakes import FakeProvider, text_turn, tool_turn

boots, build = Path(__file__).with_name("boots"), app.build_app

async def build_with_fake(config):
    script = []
    if not boots.exists():
        stray = subprocess.Popen(["sleep", "600"])
        boots.write_text(str(stray.pid))
        script = [
            tool_turn("shell", {"command": "sleep 600 >/dev/null 2>&1 &"}),
            text_turn("started"),
            tool_turn("restart", {}),
            text_turn("back soon"),
        ]
    return await build(config, provider=FakeProvider(script))

async def offline(*args):
    return None

app.build_app = build_with_fake
WindowResolver._fetch = offline
hooks.session_start_notice = lambda *args, **kwargs: offline
update_guard.MARKER_NAME = "chief-update-pending.test.json"
"""

#: Execs in place with two children running, then starts one of its own.
RESTARTS_WITH_CHILDREN = """
import os, subprocess, sys
from chief.restart.controller import collect_leftovers

if len(sys.argv) == 1:
    subprocess.Popen(["true"])
    running = subprocess.Popen(["sleep", "600"])
    again = [sys.executable, __file__, str(running.pid)]
    os.execv(sys.executable, again)
collect_leftovers()
own = subprocess.Popen(["sh", "-c", "read line; exit 7"], stdin=subprocess.PIPE)
print(own.pid, flush=True)
sys.stdin.readline()
own.communicate(b"go\\n")
print(own.returncode, flush=True)
sys.stdin.readline()
"""


def _children(pid: int) -> dict[int, str]:
    """Each child of a process and its state, which starts with Z for a dead one."""
    listed = subprocess.run(
        ["ps", "-A", "-o", "pid=", "-o", "ppid=", "-o", "stat="],
        capture_output=True,
        text=True,
        check=True,
    ).stdout
    rows = (line.split() for line in listed.splitlines())
    return {int(child): stat for child, parent, stat in rows if int(parent) == pid}


async def _until(happened: Callable[[], bool], what: Callable[[], object]) -> None:
    deadline = time.monotonic() + 15
    while not happened():
        assert time.monotonic() < deadline, what()
        await asyncio.sleep(0.05)


async def _up(log: Path, times: int) -> None:
    """Wait until the daemon has come up ``times`` times."""
    await _until(lambda: log.read_text().count("chief up") == times, log.read_text)


@asynccontextmanager
async def _daemon(tmp_path: Path, sock_path: Path) -> AsyncIterator[int]:
    """The real daemon as a process; gives its pid."""
    home, stand_in = tmp_path / "home", tmp_path / "stand_in"
    config = {
        "models": {"default": "test-model"},
        "socket_path": str(sock_path),
        "web_port": _free_port(),
        "gate": {"approved": ["shell", "restart"]},
        "typesafe": {"screen_tools": []},
        "mcp_servers": {"testsrv": {"command": list(write_server(tmp_path))}},
    }
    _write(home / "config.yaml", yaml.safe_dump(config))
    _write(stand_in / "sitecustomize.py", STAND_IN)
    env = {
        **os.environ,
        "CHIEF_HOME": str(home),
        "PYTHONPATH": f"{stand_in}{os.pathsep}{code_dir()}",
    }
    argv = [sys.executable, "-P", "-m", "chief.entrypoint"]
    with open(tmp_path / "log", "wb") as log:
        daemon = subprocess.Popen(argv, env=env, cwd=tmp_path, stdout=log, stderr=log)
    try:
        yield daemon.pid
        daemon.send_signal(signal.SIGTERM)
        await asyncio.to_thread(daemon.wait, 15)
    finally:
        for pid in _children(daemon.pid):
            os.kill(pid, signal.SIGKILL)
        daemon.kill()
        daemon.wait()


async def test_a_restart_leaves_no_dead_children(
    tmp_path: Path, sock_path: Path
) -> None:
    async with _daemon(tmp_path, sock_path) as chief:
        await _up(tmp_path / "log", 1)
        streams = await asyncio.open_unix_connection(str(sock_path))
        send_frame(streams, "start a server")
        assert (await read_finals(streams, 1))[0]["text"] == "started"
        # The shell, the MCP server and the stray, once git is done.
        await _until(lambda: len(_children(chief)) == 3, lambda: _children(chief))
        before = _children(chief).keys()
        stray = int((tmp_path / "stand_in/boots").read_text())
        send_frame(streams, "restart")
        assert (await read_finals(streams, 1))[0]["text"] == "back soon"
        streams[1].close()
        await _up(tmp_path / "log", 2)
        # Chief ended the two it started, and left the stray alone.
        left = _children(chief)
        assert before & left.keys() == {stray}, left
        os.kill(stray, signal.SIGKILL)
        # Only the new MCP server is left.
        await _until(lambda: len(_children(chief)) == 1, lambda: _children(chief))
        assert not before & _children(chief).keys()


async def test_what_a_restart_left_is_collected_and_nothing_else(
    tmp_path: Path,
) -> None:
    script = tmp_path / "job.py"
    script.write_text(RESTARTS_WITH_CHILDREN)
    job = subprocess.Popen(
        [sys.executable, str(script)], stdin=subprocess.PIPE, stdout=subprocess.PIPE
    )
    assert job.stdin is not None and job.stdout is not None
    try:
        own = int(job.stdout.readline())
        # The other had ended already, or is collected as soon as it does.
        await _until(lambda: len(_children(job.pid)) == 2, lambda: _children(job.pid))
        (running,) = _children(job.pid).keys() - {own}
        os.kill(running, signal.SIGKILL)
        await _until(
            lambda: _children(job.pid).keys() == {own}, lambda: _children(job.pid)
        )
        job.stdin.write(b"\n")
        job.stdin.flush()
        assert job.stdout.readline() == b"7\n"
    finally:
        job.kill()
        job.communicate()
