"""scripts/release.py, run from a copy in a throwaway repo with a real bare origin.

Git is real. ``gh`` is a stub: PATH holds nothing but it and git, so the real one can
never be reached. It logs its arguments, answers a query for CI's runs with
``runs.json`` and one for check runs with ``checks.json``, and fails when the file is
not there. ``scripts/check.sh`` is a stand-in that leaves a file behind when it runs.
"""

import importlib.util
import json
import os
import shutil
import tomllib
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path
from types import ModuleType, SimpleNamespace

import pytest

from tests.install.test_update import _commit, _head, _write, git, upstream

__all__ = ["upstream"]  # a fixture, borrowed from the update tests

REPO = Path(__file__).resolve().parents[2]
SCRIPT = REPO / "scripts" / "release.py"
LOCK = """version = 1

[[package]]
name = "chief"
version = "0.3.0"

[[package]]
name = "x"
version = "0.3.0"
"""


def _load(path: Path) -> ModuleType:
    spec = importlib.util.spec_from_file_location("release_script", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@dataclass
class Checkout:
    """The repo to release from, its origin, and what the stand-ins leave behind."""

    repo: Path
    remote: Path
    bin: Path
    script: ModuleType
    before: str

    @property
    def outside(self) -> Path:
        return self.bin.parent

    def ci_says(self, *gates: str | None, runs: Sequence[str | None] = ()) -> None:
        """Set the conclusions of the gate job and of CI's runs; None is unfinished."""
        for name, key, conclusions in (
            ("checks.json", "check_runs", gates),
            ("runs.json", "workflow_runs", runs),
        ):
            answer = {key: [{"conclusion": conclusion} for conclusion in conclusions]}
            (self.outside / name).write_text(json.dumps(answer))

    def release(self, *args: str) -> int:
        code = self.script.main(list(args) or ["patch"])
        assert isinstance(code, int)
        return code

    @property
    def check_ran(self) -> bool:
        return (self.outside / "checked").exists()

    @property
    def gh_log(self) -> str:
        return (self.outside / "gh.log").read_text()

    def released(self, tag: str = "v0.3.1") -> bool:
        """Tell a whole release from none at all; anything between fails."""
        if _head(self.repo) == self.before:
            assert git(self.repo, "tag", "--list").split() == ["v0.3.0"]
            assert git(self.remote, "tag", "--list") == ""
            assert not git(self.repo, "diff", "HEAD", "--", "pyproject.toml", "uv.lock")
            return False
        head = _head(self.repo)
        assert git(self.repo, "rev-parse", f"{tag}^{{commit}}").strip() == head
        assert git(self.remote, "rev-parse", f"{tag}^{{commit}}").strip() == head
        assert git(self.remote, "rev-parse", "main").strip() == head
        assert git(self.repo, "log", "-1", "--format=%s").strip() == (
            f"chore(release): {tag}"
        )
        assert not git(self.repo, "status", "--porcelain")
        return True


@pytest.fixture
def checkout(
    tmp_path: Path, upstream: Path, monkeypatch: pytest.MonkeyPatch
) -> Checkout:
    script = upstream / "scripts" / "release.py"
    script.parent.mkdir()
    shutil.copy2(SCRIPT, script)
    check = script.with_name("check.sh")
    check.write_text(f"#!/bin/sh\n: > '{tmp_path}/checked'\nexit ${{CHECK_EXIT:-0}}\n")
    check.chmod(0o755)
    _write(upstream / "uv.lock", LOCK)
    _write(upstream / ".gitignore", "__pycache__/\n")
    before = _commit(upstream, "Add a new thing")
    remote = tmp_path / "remote.git"
    git(tmp_path, "init", "-q", "--bare", "-b", "main", str(remote))
    git(upstream, "remote", "add", "origin", str(remote))
    git(upstream, "push", "-q", "origin", "main")

    programs = tmp_path / "bin"
    programs.mkdir()
    real = {name: shutil.which(name) for name in ("git", "cat")}
    (programs / "git").symlink_to(real["git"] or "git")
    (programs / "gh").write_text(
        f"""#!/bin/sh
cd '{tmp_path}' || exit 1
printf '%s\\n' "$@" >> gh.log
case "$*" in
  api*/actions/workflows/ci.yml/runs*) exec '{real["cat"]}' runs.json ;;
  api*/check-runs*) exec '{real["cat"]}' checks.json ;;
  release*) [ ! -e no-release ] || {{ echo no such repo >&2; exit 1; }} ;;
esac
"""
    )
    (programs / "gh").chmod(0o755)
    monkeypatch.setenv("PATH", str(programs))
    monkeypatch.chdir(tmp_path)
    return Checkout(upstream, remote, programs, _load(script), before)


def _clock(
    checkout: Checkout,
    monkeypatch: pytest.MonkeyPatch,
    age: float = 0,
    tick: Callable[[int], None] = lambda _: None,
) -> list[float]:
    """Start the script's clock ``age`` seconds after HEAD; only its sleeps move it.

    ``tick`` gets the number of sleeps so far after each one. Returns the sleeps.
    """
    start = int(git(checkout.repo, "show", "-s", "--format=%ct", "HEAD")) + age
    slept: list[float] = []

    def sleep(seconds: float) -> None:
        slept.append(seconds)
        tick(len(slept))

    # The script's own name for it: subprocess sleeps too, through the real module.
    clock = SimpleNamespace(sleep=sleep, time=lambda: start + sum(slept))
    monkeypatch.setattr(checkout.script, "time", clock)
    return slept


def test_a_passing_check_run_is_enough(checkout: Checkout) -> None:
    checkout.ci_says("success", runs=["success"])
    assert checkout.release() == 0
    assert checkout.released()
    assert not checkout.check_ran
    asked, created = checkout.gh_log.split("release\ncreate\n")
    assert f"/commits/{checkout.before}/check-runs\n" in asked
    assert f"\nhead_sha={checkout.before}\n" in asked
    assert created.startswith("v0.3.1\n--verify-tag\n--title\nv0.3.1\n")
    assert "- Add a new thing" in created  # the default notes


def test_the_check_run_it_asks_for_is_the_one_ci_makes(checkout: Checkout) -> None:
    checkout.ci_says("success")
    checkout.release()
    (asked,) = [w for w in checkout.gh_log.splitlines() if w.startswith("check_name=")]
    job = asked.removeprefix("check_name=")
    assert f"    name: {job}\n" in (REPO / ".github/workflows/ci.yml").read_text()


@pytest.mark.parametrize("last", ["success", "failure"])
def test_a_running_check_run_is_waited_for(
    checkout: Checkout, monkeypatch: pytest.MonkeyPatch, last: str
) -> None:
    answers: list[str | None] = [None, last]
    checkout.ci_says(None)
    _clock(checkout, monkeypatch, tick=lambda _: checkout.ci_says(answers.pop(0)))
    passed = last == "success"
    assert checkout.release() == (0 if passed else 1)
    assert answers == []
    assert checkout.released() is passed
    assert not checkout.check_ran


@pytest.mark.parametrize("gates", [[], ["success"]], ids=["no gate", "an old gate"])
@pytest.mark.parametrize("last", ["success", "failure", "cancelled"])
def test_a_run_still_going_is_waited_for_whatever_the_gate_says(
    checkout: Checkout, monkeypatch: pytest.MonkeyPatch, gates: list[str], last: str
) -> None:
    checkout.ci_says(*gates, runs=[None])

    def tick(sleeps: int) -> None:
        if sleeps == 2:
            checkout.ci_says(last, runs=[last])

    waits = _clock(checkout, monkeypatch, tick=tick)
    passed = last == "success"
    assert checkout.release() == (0 if passed else 1)
    assert len(waits) == 2
    assert checkout.released() is passed
    assert not checkout.check_ran


@pytest.mark.parametrize("last", ["success", "failure"])
def test_a_new_commit_gets_a_minute_for_its_run_to_appear(
    checkout: Checkout, monkeypatch: pytest.MonkeyPatch, last: str
) -> None:
    checkout.ci_says()

    def tick(sleeps: int) -> None:
        if sleeps == 4:  # the last look of that minute
            checkout.ci_says(runs=[None])
        elif sleeps == 6:
            checkout.ci_says(last, runs=[last])

    waits = _clock(checkout, monkeypatch, age=5, tick=tick)
    passed = last == "success"
    assert checkout.release() == (0 if passed else 1)
    assert len(waits) == 6
    assert checkout.released() is passed
    assert not checkout.check_ran


@pytest.mark.parametrize(("age", "waited"), [(5, 60), (110, 60), (130, 0), (86400, 0)])
def test_only_a_new_commit_without_a_run_is_waited_for_before_the_check(
    checkout: Checkout, monkeypatch: pytest.MonkeyPatch, age: float, waited: float
) -> None:
    checkout.ci_says()
    waits = _clock(checkout, monkeypatch, age=age)
    assert checkout.release() == 0
    assert sum(waits) == waited
    assert checkout.check_ran
    assert checkout.released()


@pytest.mark.parametrize("ended", ["cancelled", "success"])
def test_a_run_that_ended_without_the_gate_is_refused(
    checkout: Checkout, ended: str, capsys: pytest.CaptureFixture[str]
) -> None:
    checkout.ci_says(runs=[ended])
    assert checkout.release() == 1
    assert not checkout.released()
    assert not checkout.check_ran
    assert f"no {checkout.script.CHECK_RUN}" in capsys.readouterr().err


@pytest.mark.parametrize(
    "conclusions", [["failure"], ["cancelled"], ["success", "failure"]]
)
def test_a_failed_check_run_is_refused(
    checkout: Checkout, conclusions: list[str], capsys: pytest.CaptureFixture[str]
) -> None:
    checkout.ci_says(*conclusions)
    assert checkout.release() == 1
    assert not checkout.released()
    assert not checkout.check_ran
    assert conclusions[-1] in capsys.readouterr().err


@pytest.mark.parametrize("why", ["no run", "gh fails", "gh missing", "not pushed"])
@pytest.mark.parametrize("passes", [True, False])
def test_with_no_check_run_to_go_by_it_runs_the_check(
    checkout: Checkout, monkeypatch: pytest.MonkeyPatch, why: str, passes: bool
) -> None:
    if why == "no run":
        checkout.ci_says()
        _clock(checkout, monkeypatch, age=86400)
    elif why == "gh missing":
        (checkout.bin / "gh").unlink()
    elif why == "not pushed":
        checkout.ci_says("success")
        _write(checkout.repo / "README.md", "newer\n")
        checkout.before = _commit(checkout.repo, "Not on origin yet")
    monkeypatch.setenv("CHECK_EXIT", "0" if passes else "1")
    assert checkout.release() == (0 if passes else 1)
    assert checkout.check_ran
    assert checkout.released() is passes


def test_a_dirty_tree_is_refused(
    checkout: Checkout, capsys: pytest.CaptureFixture[str]
) -> None:
    checkout.ci_says("success")
    (checkout.repo / "README.md").write_text("uncommitted\n")
    assert checkout.release() == 1
    assert not checkout.released()
    assert "README.md" in capsys.readouterr().err


def test_a_detached_head_is_refused(
    checkout: Checkout, capsys: pytest.CaptureFixture[str]
) -> None:
    checkout.ci_says("success")
    git(checkout.repo, "checkout", "-q", "--detach")
    assert checkout.release() == 1
    assert not checkout.released()
    assert "branch" in capsys.readouterr().err


def test_an_existing_tag_is_refused(
    checkout: Checkout, capsys: pytest.CaptureFixture[str]
) -> None:
    checkout.ci_says("success")
    git(checkout.repo, "tag", "v0.3.1")
    assert checkout.release() == 1
    assert _head(checkout.repo) == checkout.before
    assert "v0.3.1 already exists" in capsys.readouterr().err


@pytest.mark.parametrize(
    ("part", "version"), [("major", "1.0.0"), ("minor", "0.4.0"), ("patch", "0.3.1")]
)
def test_the_version_is_bumped_in_both_files(
    checkout: Checkout, part: str, version: str
) -> None:
    """A stale lock version makes every `uv run` rewrite uv.lock (#157)."""
    checkout.ci_says("success")
    assert checkout.release(part) == 0
    assert checkout.released(f"v{version}")
    project = tomllib.loads((checkout.repo / "pyproject.toml").read_text())["project"]
    assert project == {"name": "chief", "version": version}
    lock = tomllib.loads((checkout.repo / "uv.lock").read_text())["package"]
    assert [package["version"] for package in lock] == [version, "0.3.0"]


def test_the_notes_file_becomes_the_release_notes(checkout: Checkout) -> None:
    """Named from where the caller is; gh runs in the checkout."""
    checkout.ci_says("success")
    notes = checkout.outside / "notes.md"
    notes.write_text("What is new\n")
    assert checkout.release("patch", "--notes", "notes.md") == 0
    assert checkout.released()
    assert checkout.gh_log.endswith(f"--notes-file\n{notes}\n")


def test_a_missing_notes_file_is_refused(checkout: Checkout) -> None:
    checkout.ci_says("success")
    with pytest.raises(SystemExit) as stopped:
        checkout.release("patch", "--notes", "nowhere.md")
    assert stopped.value.code == 2
    assert not checkout.released()


def test_a_failed_github_release_leaves_the_command_to_run_by_hand(
    checkout: Checkout, capsys: pytest.CaptureFixture[str]
) -> None:
    checkout.ci_says("success")
    (checkout.outside / "no-release").touch()
    notes = checkout.outside / "notes.md"
    notes.write_text("What is new\n")
    assert checkout.release("patch", "--notes", "notes.md") == 0
    assert checkout.released()
    warning = capsys.readouterr().err
    assert "no such repo" in warning
    assert (
        f"cd {checkout.repo} && gh release create v0.3.1 --verify-tag "
        f"--title v0.3.1 --notes-file {notes}\n"
    ) in warning


def test_an_origin_that_can_not_be_reached_is_reported(
    checkout: Checkout, capsys: pytest.CaptureFixture[str]
) -> None:
    checkout.remote.rename(checkout.outside / "gone")
    assert checkout.release() == 1
    assert _head(checkout.repo) == checkout.before
    assert "ls-remote" in capsys.readouterr().err


def test_the_script_can_be_run() -> None:
    assert os.access(SCRIPT, os.X_OK)
