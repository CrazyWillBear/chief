"""The ``chief`` command: command.sh, which is root's, and launcher.sh behind it."""

import os
import re
import shutil
import subprocess
from collections.abc import Callable
from pathlib import Path

import pytest

from chief.home import code_dir

SOURCE = code_dir() / "src" / "chief" / "install"
JOB = "com.chief.daemon"


@pytest.fixture
def box(tmp_path: Path) -> Path:
    """The command as install.sh writes it, on a machine whose tools say their words."""
    code = tmp_path / "code" / "src" / "chief" / "install"
    code.mkdir(parents=True)
    for name in ("launcher.sh", "usage.txt"):
        shutil.copy(SOURCE / name, code)
    command = tmp_path / "chief"
    command.write_text(
        f"#!/bin/bash\nCHIEF_USER=chiefbot\nREPO_DIR={tmp_path / 'code'}\n"
        f"UV_BIN={tmp_path / 'uv'}\nMAC_JOB={tmp_path / 'job.plist'}\n"
        + (SOURCE / "command.sh").read_text()
    )
    _tool(tmp_path, "uv", 'echo "env=${UV_PROJECT_ENVIRONMENT:-}"; echo uv "$@"')
    _tool(tmp_path, "sudo", 'echo sudo "$@"')
    _tool(tmp_path, "sleep", ":")
    return tmp_path


def _tool(box: Path, name: str, body: str) -> None:
    (box / name).write_text(f"#!/usr/bin/env bash\n{body}\n")
    (box / name).chmod(0o755)


def _chief(box: Path, *words: str, user: str = "alice", **env: str) -> list[str]:
    """Run ``chief <words>`` as ``user``, whose uid is not root's."""
    _tool(box, "id", f'[ "$1" = -un ] && echo {user} || echo 501')
    done = subprocess.run(
        ["bash", str(box / "chief"), *words],
        capture_output=True,
        text=True,
        env={
            "PATH": f"{box}:{os.environ['PATH']}",
            "HOME": str(box / "home"),
            **env,
        },
    )
    assert done.returncode == 0, done.stderr
    return done.stdout.splitlines()


def test_as_chief_a_command_runs_directly_with_its_words_unchanged(box: Path) -> None:
    out = _chief(box, "session", "new", "two words", user="chiefbot")
    run = "uv run --frozen python -m"
    assert out == ["env=", f"{run} chief.install session new two words"]
    assert _chief(box, "run", user="chiefbot")[-1] == f"{run} chief.entrypoint"
    out = _chief(box, "cli", "--thread", "side", user="chiefbot")
    assert out[-1] == f"{run} chief.cli --thread side"


@pytest.mark.parametrize("command", ["status", "run", "update", "nonsense"])
def test_from_another_account_nothing_of_chiefs_runs_before_the_switch(
    box: Path, command: str
) -> None:
    body = box / "code" / "src" / "chief" / "install" / "launcher.sh"
    body.write_text("echo ran as the owner\n")
    assert _chief(box, command, "x") == [
        f"sudo -H -u chiefbot env UV_BIN={box / 'uv'} /bin/bash {body} {command} x"
    ]


def test_help_and_the_service_never_run_chiefs_code(box: Path) -> None:
    body = box / "code" / "src" / "chief" / "install" / "launcher.sh"
    body.write_text("echo ran as the owner\n")
    _tool(box, "uname", "echo Linux")
    assert _chief(box, "start") == ["sudo systemctl start chief.service", "started."]
    assert _chief(box, "stop") == ["sudo systemctl stop chief.service", "stopped."]
    assert "chief squad" in "\n".join(_chief(box, "help"))


def test_a_mac_starts_and_stops_both_jobs_and_waits_for_the_end(box: Path) -> None:
    """A start right after a stop would otherwise meet a job still ending."""
    home = os.path.expanduser("~root")  # stands in for chief's
    text = (box / "chief").read_text()
    (box / "chief").write_text(text.replace("CHIEF_USER=chiefbot", "CHIEF_USER=root"))
    _tool(box, "uname", "echo Darwin")
    calls = box / "calls"
    # The desktop's is still there the first time it is asked, and gone the second.
    # Without that login its commands fail, which stops nothing.
    _tool(
        box,
        "sudo",
        f'echo "$@" >> {calls}\n'
        'case "$2 $3" in "print system"*) exit 1 ;; "print "*) ;; *gui*) exit 1 ;; '
        "*) exit 0 ;; esac\n"
        f'[ "$(grep -c "print gui" {calls})" -lt 2 ]',
    )
    assert _chief(box, "stop") == ["stopped."]
    assert _chief(box, "start") == ["started."]
    boot, desktop = f"system/{JOB}", f"gui/501/{JOB}"
    assert calls.read_text().splitlines() == [
        f"launchctl bootout {boot}",
        f"launchctl bootout {desktop}",
        f"launchctl print {boot}",
        f"launchctl print {desktop}",
        f"launchctl print {boot}",
        f"launchctl print {desktop}",
        f"launchctl bootstrap gui/501 {home}/Library/LaunchAgents/{JOB}.plist",
        f"launchctl kickstart {desktop}",
        f"launchctl bootstrap system {box / 'job.plist'}",
        f"launchctl kickstart {boot}",
    ]


def test_a_job_that_is_not_loaded_keeps_neither_from_stopping(box: Path) -> None:
    _tool(box, "uname", "echo Darwin")
    text = (box / "chief").read_text()
    (box / "chief").write_text(text.replace("CHIEF_USER=chiefbot", "CHIEF_USER=root"))
    calls = box / "calls"
    _tool(box, "sudo", f'echo "$@" >> {calls}; exit 1')
    assert _chief(box, "stop") == ["stopped."]
    assert f"launchctl bootout gui/501/{JOB}" in calls.read_text()


@pytest.mark.parametrize("own", [True, False])
def test_uninstall_runs_as_you_in_your_own_environment(box: Path, own: bool) -> None:
    if not own:  # the checkout is chief's, so its environment is closed to you
        body = box / "code" / "src" / "chief" / "install" / "launcher.sh"
        body.write_text(body.read_text().replace("[ -O . ]", "false"))
    venv = "" if own else str(box / "home" / ".cache/chief/venv")
    assert _chief(box, "uninstall", "--yes") == [
        f"env={venv}",
        "uv run --frozen python -m chief.install uninstall --yes",
    ]


def test_the_service_logs_to_the_file_it_names(box: Path) -> None:
    log = box / "chief.log"
    assert _chief(box, "run", user="chiefbot", CHIEF_LOG=str(log)) == []
    assert "chief.entrypoint" in log.read_text()


def test_the_service_does_not_write_its_log_through_a_link(box: Path) -> None:
    other, log = box / "other", box / "chief.log"
    other.write_text("kept")
    log.symlink_to(other)
    assert _chief(box, "run", user="chiefbot", CHIEF_LOG=str(log)) == []
    assert other.read_text() == "kept"
    assert not log.is_symlink() and "chief.entrypoint" in log.read_text()


@pytest.mark.parametrize("make", [os.mkfifo, Path.mkdir])
def test_the_service_logs_only_to_a_regular_file(
    box: Path, make: Callable[[Path], None]
) -> None:
    log = box / "chief.log"
    make(log)
    assert _chief(box, "run", user="chiefbot", CHIEF_LOG=str(log)) == []
    assert "chief.entrypoint" in log.read_text()


def test_the_launcher_never_rewrites_the_lockfile() -> None:
    """A rewritten uv.lock dirties the tree and blocks `chief update` (#157)."""
    runs = re.findall(
        r'"\$UV_BIN" run( --frozen)?', (SOURCE / "launcher.sh").read_text()
    )
    assert runs and all(runs), "every launcher `uv run` must pass --frozen"
