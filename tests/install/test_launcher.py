"""The ``chief`` command: launcher.sh, and who it runs each command as."""

import os
import re
import shutil
import subprocess
from pathlib import Path

import pytest

from chief.home import code_dir

BODY = code_dir() / "src" / "chief" / "install" / "launcher.sh"


@pytest.fixture
def box(tmp_path: Path) -> Path:
    """A checkout holding just the launcher, with uv and sudo that say their words."""
    launcher = tmp_path / "code" / BODY.relative_to(code_dir())
    launcher.parent.mkdir(parents=True)
    shutil.copy(BODY, launcher)
    for name in ("uv", "sudo"):
        fake = tmp_path / name
        fake.write_text(
            f'#!/usr/bin/env bash\necho "env=${{UV_PROJECT_ENVIRONMENT:-}}"\n'
            f'printf "%s\\n" {name} "$@"\n'
        )
        fake.chmod(0o755)
    return tmp_path


def _chief(box: Path, *words: str, owner: str | None = None) -> list[str]:
    """Run ``chief <words>``; ``owner`` fakes whose checkout it is."""
    if owner is not None:
        ls = box / "ls"
        ls.write_text(f"#!/usr/bin/env bash\necho drwxr-xr-x 1 {owner} {owner} 1 .\n")
        ls.chmod(0o755)
    env = {
        "PATH": f"{box}:{os.environ['PATH']}",
        "HOME": str(box / "home"),
        "UV_BIN": str(box / "uv"),
    }
    return subprocess.run(
        ["bash", str(box / "code" / BODY.relative_to(code_dir())), *words],
        capture_output=True,
        text=True,
        check=True,
        env=env,
    ).stdout.splitlines()


def test_chiefs_own_commands_run_directly_with_their_words_unchanged(box: Path) -> None:
    out = _chief(box, "session", "new", "--flag", "two words", "")
    run = ["uv", "run", "--frozen", "python", "-m", "chief.install"]
    assert out == ["env=", *run, "session", "new", "--flag", "two words", ""]


def test_from_another_account_they_run_as_the_checkouts_owner(box: Path) -> None:
    out = _chief(box, "status", owner="chiefbot")
    run = [str(box / "uv"), "run", "--frozen", "python", "-m", "chief.install"]
    assert out == ["env=", "sudo", "-H", "-u", "chiefbot", *run, "status"]
    assert _chief(box, "run", owner="chiefbot")[-1] == "chief.entrypoint"
    out = _chief(box, "cli", "--thread", "side", owner="chiefbot")
    assert out[1:4] == ["sudo", "-H", "-u"]
    assert out[-3:] == ["chief.cli", "--thread", "side"]


@pytest.mark.parametrize("command", ["start", "stop", "uninstall"])
def test_what_needs_your_sudo_runs_as_you_in_your_own_environment(
    box: Path, command: str
) -> None:
    out = _chief(box, command, "--yes", owner="chiefbot")
    assert out[0] == f"env={box / 'home' / '.cache/chief/venv'}"
    assert out[1] == "uv" and out[-2:] == [command, "--yes"]


def test_help_names_the_squad_and_session_commands(box: Path) -> None:
    out = "\n".join(_chief(box, "help"))
    assert "chief squad" in out and "chief session" in out


def test_the_launcher_never_rewrites_the_lockfile() -> None:
    """A rewritten uv.lock dirties the tree and blocks `chief update` (#157)."""
    runs = re.findall(r'"\$UV_BIN" run( --frozen)?', BODY.read_text())
    assert runs and all(runs), "every launcher `uv run` must pass --frozen"
