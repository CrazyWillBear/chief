"""Where the instance lives, and what is seeded into it."""

import os
import re
import stat
import subprocess
import sys
from pathlib import Path

import pytest

from chief.home import chief_home, code_dir, enter_home, seed_instance
from chief.pkg import cli as pkg_cli
from chief.subagents import AgentRegistry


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
    monkeypatch.delenv("UV_PROJECT", raising=False)
    monkeypatch.delenv("CHIEF_CODE", raising=False)
    assert enter_home() == home
    assert stat.S_IMODE(home.stat().st_mode) == 0o700
    assert Path.cwd() == home.resolve()
    assert os.environ["CHIEF_HOME"] == str(home)
    assert os.environ["CHIEF_CODE"] == str(code_dir())
    # Process-wide, it would point `uv add` in any other project at chief's.
    assert "UV_PROJECT" not in os.environ


def test_agent_facing_uv_commands_name_the_project() -> None:
    """The shell's cwd is the instance, which holds no uv project."""
    bare = re.compile(r"uv\s+(?:run|sync)\b(?!\s+--(?:project|directory)\b)")
    # Installers are covered by running them: they export UV_PROJECT instead.
    offenders = [
        f"{path.relative_to(code_dir())}: {match.group()}"
        for root in ("packages", "core-skills", "core-agents")
        for path in sorted((code_dir() / root).rglob("*"))
        if path.suffix in (".md", ".py") and "tests" not in path.parts
        for match in bare.finditer(path.read_text())
    ]
    assert offenders == []


def test_seeding_fills_what_is_missing_and_keeps_edits(tmp_path: Path) -> None:
    code, home = tmp_path / "code", tmp_path / "home"
    _write(code / "core-skills/README.md", "about the source side\n")
    _write(code / "core-skills/self-edit/SKILL.md", "shipped\n")
    _write(code / "core-skills/swarm/SKILL.md", "shipped\n")
    _write(code / "core-classifiers/README.md", "about the source side\n")
    _write(code / "core-classifiers/wake-judge.md", "shipped\n")
    _write(code / "core-agents/README.md", "about the source side\n")
    _write(code / "core-agents/general.md", "shipped\n")
    _write(home / "skills/swarm/SKILL.md", "chief's own edit\n")
    _write(home / "agents/general.md", "chief's own edit\n")

    seeded = seed_instance(code, home)

    assert sorted(seeded) == ["classifiers/wake-judge.md", "skills/self-edit/SKILL.md"]
    assert (home / "skills/self-edit/SKILL.md").read_text() == "shipped\n"
    assert (home / "skills/swarm/SKILL.md").read_text() == "chief's own edit\n"
    assert (home / "agents/general.md").read_text() == "chief's own edit\n"
    assert not (home / "skills/README.md").exists()
    assert not (home / "classifiers/README.md").exists()
    assert not (home / "agents/README.md").exists()
    assert (home / "data").is_dir()
    assert (home / "agents").is_dir()
    assert stat.S_IMODE((home / "secrets").stat().st_mode) == 0o700
    assert seed_instance(code, home) == []


def _commit(code: Path, path: str, text: str) -> None:
    _write(code / path, text)
    identity = ["-c", "user.name=t", "-c", "user.email=t@example.invalid"]
    for args in (["add", path], ["commit", "-qm", path]):
        subprocess.run(["git", *identity, *args], cwd=code, check=True)


def test_seeding_replaces_an_unedited_older_copy(tmp_path: Path) -> None:
    """A stale core skill goes on promising what core no longer does."""
    code, home = tmp_path / "code", tmp_path / "home"
    code.mkdir()
    subprocess.run(["git", "init", "-q"], cwd=code, check=True)
    # Core's skills were tracked under skills/ before they moved to core-skills/.
    _commit(code, "skills/self-edit/SKILL.md", "oldest\n")
    _commit(code, "core-skills/self-edit/SKILL.md", "older\n")
    _commit(code, "core-skills/self-edit/SKILL.md", "current\n")
    _commit(code, "core-skills/swarm/SKILL.md", "older\n")
    _commit(code, "core-skills/swarm/SKILL.md", "current\n")
    _commit(code, "core-skills/messaging/SKILL.md", "current\n")
    _write(home / "skills/self-edit/SKILL.md", "oldest\n")
    _write(home / "skills/swarm/SKILL.md", "chief's own edit\n")
    _write(home / "skills/messaging/SKILL.md", "current\n")

    assert seed_instance(code, home) == ["skills/self-edit/SKILL.md"]
    assert (home / "skills/self-edit/SKILL.md").read_text() == "current\n"
    assert (home / "skills/swarm/SKILL.md").read_text() == "chief's own edit\n"

    _write(home / "skills/self-edit/SKILL.md", "older\n")

    assert seed_instance(code, home) == ["skills/self-edit/SKILL.md"]
    assert (home / "skills/self-edit/SKILL.md").read_text() == "current\n"


def test_seeding_replaces_an_unedited_older_general_agent(tmp_path: Path) -> None:
    code, home = tmp_path / "code", tmp_path / "home"
    code.mkdir()
    subprocess.run(["git", "init", "-q"], cwd=code, check=True)
    _commit(code, "core-agents/general.md", "older\n")
    _commit(code, "core-agents/general.md", "current\n")
    _write(home / "agents/general.md", "older\n")

    assert seed_instance(code, home) == ["agents/general.md"]
    assert (home / "agents/general.md").read_text() == "current\n"

    _write(home / "agents/general.md", "edited\n")

    assert seed_instance(code, home) == []
    assert (home / "agents/general.md").read_text() == "edited\n"


def test_the_checkout_seeds_the_general_agent() -> None:
    general = AgentRegistry(code_dir() / "core-agents").get("general")
    assert general is not None
    assert general.tools is None
    assert general.model is None
    assert general.system_prompt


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
