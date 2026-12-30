"""The window to chief's desktop that opens at the owner's login on a Mac."""

import plistlib
import subprocess
from pathlib import Path

import pytest

from chief.install import window
from chief.install.window import (
    window_jobs,
    window_port,
    window_removal_steps,
    window_steps,
)
from tests.install.fakes import FakeRunner

_LISTENING = (
    "tcp4  0  0  127.0.0.1.{port}   *.*   LISTEN   0  0  131072  131072  {who}  00180\n"
)
_OURS = _LISTENING.format(port=5901, who="launchd:1")
_OURS_BEFORE_26 = _LISTENING.format(port=5901, who="1  0")
_THEIRS = _LISTENING.format(port=5901, who="Python:14")


def _install(home: Path, port: int) -> None:
    folder = home / "Library" / "LaunchAgents"
    folder.mkdir(parents=True)
    for label, text in window_jobs("chief", port).items():
        (folder / f"{label}.plist").write_text(text)


def test_the_relay_is_macos_own_and_only_this_mac_reaches_it() -> None:
    relay = plistlib.loads(window_jobs("chief", 5901)["com.chief.relay"].encode())
    assert relay["ProgramArguments"] == ["/usr/bin/nc", "127.0.0.1", "5900"]
    assert relay["Sockets"]["Listeners"] == {
        "SockNodeName": "127.0.0.1",
        "SockServiceName": "5901",
    }
    assert "RunAtLoad" not in relay


@pytest.mark.parametrize(
    ("desktop_open", "listening", "opened"),
    [
        (False, _OURS, "open vnc://chief@127.0.0.1:5901"),
        (False, _OURS_BEFORE_26, "open vnc://chief@127.0.0.1:5901"),
        (True, _OURS, ""),
        (False, _THEIRS, "osascript"),
        (False, "", "osascript"),
    ],
    ids=[
        "closed",
        "closed, before macOS 26",
        "open already",
        "another program's port",
        "no relay",
    ],
)
def test_the_window_opens_only_when_needed_and_only_on_the_relay(
    tmp_path: Path, desktop_open: bool, listening: str, opened: str
) -> None:
    job = plistlib.loads(window_jobs("chief", 5901)["com.chief.window"].encode())
    assert job["RunAtLoad"] is True and "KeepAlive" not in job
    fakes = {
        "pgrep": f'[ "$*" = "-u chief -x Finder" ] && exit {0 if desktop_open else 1}',
        "netstat": f"printf %s '{listening}'",
        "sleep": "",
        "open": 'echo "open $*"',
        "osascript": 'echo "osascript $*"',
    }
    for name, body in fakes.items():
        (tmp_path / name).write_text(f"#!/bin/sh\n{body}\n")
        (tmp_path / name).chmod(0o755)
    done = subprocess.run(
        job["ProgramArguments"],
        env={"PATH": f"{tmp_path}:/usr/bin:/bin"},
        capture_output=True,
        text=True,
        check=False,
    )
    assert done.stdout.startswith(opened) and bool(done.stdout) is bool(opened)
    if opened == "osascript":
        assert "log in as chief" in done.stdout


def test_a_port_another_program_has_is_never_picked(tmp_path: Path) -> None:
    free, taken = FakeRunner(), FakeRunner(stdout={"netstat": _THEIRS})
    assert window_port(tmp_path, free) == 5901
    assert window_port(tmp_path, taken) == 5902
    _install(tmp_path, 5903)
    # The owner's keychain knows chief's password by this port.
    assert window_port(tmp_path, free) == 5903


def test_a_rerun_keeps_the_port_its_own_relay_listens_on(tmp_path: Path) -> None:
    _install(tmp_path, 5901)
    assert window_port(tmp_path, FakeRunner(stdout={"netstat": _OURS})) == 5901
    assert window_port(tmp_path, FakeRunner(stdout={"netstat": _THEIRS})) == 5902


def test_no_free_port_ends_the_install(tmp_path: Path) -> None:
    lines = "".join(_LISTENING.format(port=p, who="x:1") for p in window.PORTS)
    with pytest.raises(RuntimeError, match="5901 to 5909"):
        window_port(tmp_path, FakeRunner(stdout={"netstat": lines}))


def test_both_jobs_go_in_the_owners_account_and_leave_it_again(tmp_path: Path) -> None:
    folder = f"{tmp_path}/Library/LaunchAgents"
    assert [" ".join(s.command()) for s in window_steps(Path("/s"), tmp_path)] == [
        f"mkdir -p {folder}",
        *(
            f"install -m 0644 /s/{label}.plist {folder}/{label}.plist"
            for label in ("com.chief.relay", "com.chief.window")
        ),
    ]
    _install(tmp_path, 5901)
    for step in window_removal_steps(tmp_path, 501):
        assert step.run_as is None
        assert "gui/$1/$0" in " ".join(step.command())
        subprocess.run(step.command(), check=True, capture_output=True)
    assert not list(Path(folder).iterdir())
