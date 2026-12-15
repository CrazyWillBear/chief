"""Where the instance lives, and what is seeded into it."""

import os
import stat
import subprocess
import sys
from pathlib import Path

import pytest

from chief.home import chief_home, code_dir, enter_home, seed_instance
from chief.pkg import cli as pkg_cli


def _write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)


def test_chief_home_env_wins(tmp_path: Path) -> None:
    assert chief_home({"CHIEF_HOME": str(tmp_path)}) == tmp_path


def test_the_default_home_is_dot_chief(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    assert chief_home({}) == tmp_path / ".chief"
    assert chief_home({"CHIEF_HOME": ""}) == tmp_path / ".chief"


def test_code_dir_is_the_checkout() -> None:
    assert (code_dir() / "pyproject.toml").exists()


def test_enter_home_creates_and_enters_the_instance(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = tmp_path / "instance"
    monkeypatch.setenv("CHIEF_HOME", str(home))
    assert enter_home() == home
    assert stat.S_IMODE(home.stat().st_mode) == 0o700
    assert Path.cwd() == home.resolve()
    assert os.environ["CHIEF_HOME"] == str(home)
    assert os.environ["UV_PROJECT"] == str(code_dir())


def test_seeding_fills_what_is_missing_and_keeps_edits(tmp_path: Path) -> None:
    code, home = tmp_path / "code", tmp_path / "home"
    _write(code / "core-skills/README.md", "about the source side\n")
    _write(code / "core-skills/self-edit/SKILL.md", "shipped\n")
    _write(code / "core-skills/swarm/SKILL.md", "shipped\n")
    _write(code / "core-classifiers/README.md", "about the source side\n")
    _write(code / "core-classifiers/wake-judge.md", "shipped\n")
    _write(home / "skills/swarm/SKILL.md", "chief's own edit\n")

    seeded = seed_instance(code, home)

    assert sorted(seeded) == ["classifiers/wake-judge.md", "skills/self-edit/SKILL.md"]
    assert (home / "skills/self-edit/SKILL.md").read_text() == "shipped\n"
    assert (home / "skills/swarm/SKILL.md").read_text() == "chief's own edit\n"
    assert not (home / "skills/README.md").exists()
    assert not (home / "classifiers/README.md").exists()
    assert (home / "data").is_dir()
    assert (home / "agents").is_dir()
    assert stat.S_IMODE((home / "secrets").stat().st_mode) == 0o700
    assert seed_instance(code, home) == []


def test_the_checkout_ships_no_instance_dirs() -> None:
    tracked = subprocess.run(
        ["git", "ls-files", "config.yaml", "secrets", "data", "skills"]
        + ["classifiers", "agents"],
        cwd=code_dir(),
        capture_output=True,
        text=True,
        check=True,
    )
    assert tracked.stdout == ""


def test_the_apply_clis_write_to_the_instance(tmp_path: Path) -> None:
    for command in (
        ["chief.registry_apply", "probe"],
        ["chief.config_apply", "web_port=9001"],
    ):
        subprocess.run([sys.executable, "-m", *command], cwd=tmp_path, check=True)

    assert "probe" in (chief_home() / "data/installed.yaml").read_text()
    assert "9001" in (chief_home() / "config.yaml").read_text()
    assert not list(tmp_path.iterdir())


def test_chief_pkg_clones_into_the_instance(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cloned: list[Path] = []
    monkeypatch.setattr(
        "chief.pkg.cli.clone_if_missing", lambda _, at: cloned.append(at.resolve())
    )
    monkeypatch.setattr("chief.pkg.cli.pull_clone", lambda _: "current")
    monkeypatch.chdir(tmp_path)
    pkg_cli.main(["update"])
    assert cloned == [chief_home().resolve() / "data/packages"]
