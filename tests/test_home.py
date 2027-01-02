"""Where the instance lives, and what is seeded into it."""

import os
import re
import stat
import subprocess
import sys
from collections.abc import Callable
from dataclasses import replace
from pathlib import Path

import pytest

from chief.classifier_defs import ClassifierRegistry
from chief.classifier_files import keep_mine, load_records
from chief.home import chief_home, code_dir, enter_home
from chief.instance_seed import seed_instance
from chief.pkg import cli as pkg_cli
from chief.pkg.sync import Synced
from chief.skills import SkillLibrary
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
    _write(code / "core-skills/other/SKILL.md", "shipped\n")
    _write(code / "core-classifiers/README.md", "about the source side\n")
    _write(code / "core-classifiers/wake-judge.md", "shipped\n")
    _write(code / "core-agents/README.md", "about the source side\n")
    _write(code / "core-agents/general.md", "shipped\n")
    _write(home / "skills/other/SKILL.md", "chief's own edit\n")
    _write(home / "agents/general.md", "chief's own edit\n")

    seeded = seed_instance(code, home)

    assert sorted(seeded) == ["classifiers/wake-judge.md", "skills/self-edit/SKILL.md"]
    assert (home / "skills/self-edit/SKILL.md").read_text() == "shipped\n"
    assert (home / "skills/other/SKILL.md").read_text() == "chief's own edit\n"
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
    _commit(code, "core-skills/other/SKILL.md", "older\n")
    _commit(code, "core-skills/other/SKILL.md", "current\n")
    _commit(code, "core-skills/messaging/SKILL.md", "current\n")
    _write(home / "skills/self-edit/SKILL.md", "oldest\n")
    _write(home / "skills/other/SKILL.md", "chief's own edit\n")
    _write(home / "skills/messaging/SKILL.md", "current\n")

    assert seed_instance(code, home) == ["skills/self-edit/SKILL.md"]
    assert (home / "skills/self-edit/SKILL.md").read_text() == "current\n"
    assert (home / "skills/other/SKILL.md").read_text() == "chief's own edit\n"

    _write(home / "skills/self-edit/SKILL.md", "older\n")

    assert seed_instance(code, home) == ["skills/self-edit/SKILL.md"]
    assert (home / "skills/self-edit/SKILL.md").read_text() == "current\n"


_UNPINNED, _PINNED, _OTHER = (
    f"---\nname: j\n{line}---\n" for line in ("", "model: a\n", "model: b\n")
)
_OLDER, _CURRENT = f"{_PINNED}older\n", f"{_PINNED}current\n"


@pytest.mark.parametrize(
    ("held", "ends_as", "reported"),
    [
        (_OLDER, _CURRENT, False),
        (f"{_PINNED}edited\n", None, True),
        # A ``model:`` of its own, or none, is not an edit of the prompt.
        (f"{_UNPINNED}current\n", None, False),
        (f"{_OTHER}current\n", None, False),
    ],
    ids=["older", "edited", "current-no-model", "current-pinned"],
)
@pytest.mark.parametrize(
    ("source", "copy"),
    [
        ("core-agents/general.md", "agents/general.md"),
        ("packages/p/classifiers/j.md", "classifiers/j.md"),
    ],
    ids=["agent", "judge"],
)
def test_seeding_updates_only_an_unedited_copy(
    tmp_path: Path,
    source: str,
    copy: str,
    held: str,
    ends_as: str | None,
    reported: bool,
) -> None:
    code, home = tmp_path / "code", tmp_path / "home"
    code.mkdir()
    subprocess.run(["git", "init", "-q"], cwd=code, check=True)
    _commit(code, source, _OLDER)
    _commit(code, source, _CURRENT)
    _write(home / copy, held)
    kept: list[tuple[str, Path | None]] = []

    seeded = seed_instance(code, home, packages=("p",), kept=kept)

    assert seeded == ([copy] if ends_as else [])
    assert (home / copy).read_text() == (ends_as or held)
    # An edited classifier is reported, since it decides; an agent is not.
    classifier = copy.startswith("classifiers/")
    assert kept == ([(copy, code / source)] if reported and classifier else [])


def test_a_pinned_copy_of_a_file_shipped_without_a_model_is_no_edit(
    tmp_path: Path,
) -> None:
    code, home = tmp_path / "code", tmp_path / "home"
    code.mkdir()
    subprocess.run(["git", "init", "-q"], cwd=code, check=True)
    head = "---\nname: j\n"
    _commit(code, "packages/p/classifiers/j.md", f"{head}---\ncurrent\n")
    _write(home / "classifiers/j.md", f"{head}model: haiku\n---\ncurrent\n")
    kept: list[tuple[str, Path | None]] = []

    assert seed_instance(code, home, packages=("p",), kept=kept) == []
    assert kept == []


@pytest.mark.parametrize("source", ["core-classifiers", "packages/p/classifiers"])
def test_an_unedited_copy_keeps_the_model_the_new_version_no_longer_names(
    tmp_path: Path, source: str
) -> None:
    code, home = tmp_path / "code", tmp_path / "home"
    code.mkdir()
    subprocess.run(["git", "init", "-q"], cwd=code, check=True)
    pinned, unpinned = "---\nname: j\nmodel: nano\n---\n", "---\nname: j\n---\n"
    _commit(code, f"{source}/j.md", f"{pinned}older\n")
    _commit(code, f"{source}/j.md", f"{unpinned}current\n---\nmore\n")
    copy = home / "classifiers/j.md"
    _write(copy, f"{pinned}older\n")
    kept: list[tuple[str, Path | None]] = []

    assert seed_instance(code, home, ("p",), kept) == ["classifiers/j.md"]
    assert copy.read_text() == f"{pinned}current\n---\nmore\n"
    assert seed_instance(code, home, ("p",), kept) == []
    assert copy.read_text() == f"{pinned}current\n---\nmore\n"
    assert kept == []


@pytest.mark.parametrize("source", ["core-classifiers", "packages/p/classifiers"])
@pytest.mark.parametrize(
    ("own", "shipped"),
    [
        (_PINNED, (_PINNED, _UNPINNED, _UNPINNED)),
        (_PINNED, (_PINNED, _UNPINNED, _OTHER)),
        (_OTHER, (_UNPINNED, _UNPINNED, _UNPINNED)),
        (_UNPINNED, (_PINNED, _PINNED, _PINNED)),
    ],
    ids=["line-dropped", "line-changed", "line-added-here", "line-removed-here"],
)
def test_a_copy_that_differs_in_its_model_alone_takes_two_updates_in_a_row(
    tmp_path: Path, source: str, own: str, shipped: tuple[str, str, str]
) -> None:
    code, home = tmp_path / "code", tmp_path / "home"
    code.mkdir()
    subprocess.run(["git", "init", "-q"], cwd=code, check=True)
    copy = home / "classifiers/j.md"
    _commit(code, f"{source}/j.md", f"{shipped[0]}first\n")
    _write(copy, f"{own}first\n")
    kept: list[tuple[str, Path | None]] = []

    for head, prompt in zip(shipped[1:], ("second\n", "third\n"), strict=True):
        _commit(code, f"{source}/j.md", f"{head}{prompt}")

        assert seed_instance(code, home, ("p",), kept) == ["classifiers/j.md"]
        assert copy.read_text() == f"{own}{prompt}"
        assert seed_instance(code, home, ("p",), kept) == []
        assert kept == []


@pytest.mark.parametrize(
    ("source", "copy", "held"),
    [
        ("packages/p/classifiers", "classifiers", f"{_OTHER}older, edited\n"),
        ("packages/p/classifiers", "classifiers", f"{_UNPINNED}model: b\nolder\n"),
        ("packages/p/classifiers", "classifiers", ""),
        ("core-agents", "agents", f"{_OTHER}older\n"),
    ],
    ids=["prompt", "model-in-the-prompt", "emptied", "agent"],
)
def test_a_copy_with_any_other_change_stays(
    tmp_path: Path, source: str, copy: str, held: str
) -> None:
    code, home = tmp_path / "code", tmp_path / "home"
    code.mkdir()
    subprocess.run(["git", "init", "-q"], cwd=code, check=True)
    # Moved from where it was first tracked, so its history holds a removal.
    _commit(code, f"{copy}/j.md", f"{_UNPINNED}older\n")
    subprocess.run(["git", "rm", "-q", f"{copy}/j.md"], cwd=code, check=True)
    _commit(code, f"{source}/j.md", f"{_UNPINNED}current\n")
    _write(home / copy / "j.md", held)
    kept: list[tuple[str, Path | None]] = []

    assert seed_instance(code, home, ("p",), kept) == []
    assert (home / copy / "j.md").read_text() == held
    judge = copy == "classifiers"
    assert kept == ([(f"{copy}/j.md", code / source / "j.md")] if judge else [])


def test_the_recommended_gate_model_survives_the_update(tmp_path: Path) -> None:
    """The old install wrote the owner's choice where core shipped the same line."""
    path = "packages/obsidian-memory/classifiers/memory-relevance.md"
    older = [b for b in _versions(path) if b"\nmodel: openai/gpt-4.1-nano\n" in b]
    if not older:
        pytest.skip("this checkout's history has no older gate file (shallow?)")
    for number, blob in enumerate(older):
        home = tmp_path / f"home{number}"
        target = home / "classifiers/memory-relevance.md"
        target.parent.mkdir(parents=True)
        target.write_bytes(blob)

        seed_instance(code_dir(), home, packages=("obsidian-memory",))

        gate = ClassifierRegistry(home / "classifiers").get("memory-relevance")
        shipped = ClassifierRegistry((code_dir() / path).parent).get("memory-relevance")
        assert gate is not None and shipped is not None, number
        assert gate == replace(shipped, model="openai/gpt-4.1-nano"), number


def test_packages_not_listed_or_without_classifiers_seed_nothing(
    tmp_path: Path,
) -> None:
    code, home = tmp_path / "code", tmp_path / "home"
    code.mkdir()
    subprocess.run(["git", "init", "-q"], cwd=code, check=True)
    _commit(code, "packages/p/classifiers/j.md", "older\n")
    _commit(code, "packages/p/classifiers/j.md", "current\n")
    _commit(code, "packages/q/skills/s/SKILL.md", "shipped\n")
    _write(home / "classifiers/j.md", "older\n")

    assert seed_instance(code, home) == []
    assert seed_instance(code, home, packages=("q",)) == []
    assert (home / "classifiers/j.md").read_text() == "older\n"


def test_a_listed_package_absent_from_the_checkout_is_skipped(tmp_path: Path) -> None:
    """A cloned package has no copy in the checkout, only in the instance."""
    code, home = tmp_path / "code", tmp_path / "home"
    code.mkdir()

    assert seed_instance(code, home, packages=("cloned-only",)) == []


_JUDGE = "packages/auto-tool-approval/classifiers/tool-approval.md"


def _versions(*paths: str) -> list[bytes]:
    """Every committed version at any of ``paths``, from the real history."""
    shas = subprocess.run(
        ["git", "log", "--format=%H", "--", *paths],
        cwd=code_dir(),
        capture_output=True,
        text=True,
        check=True,
    ).stdout.split()
    shown = [
        subprocess.run(
            ["git", "show", f"{sha}:{path}"],
            cwd=code_dir(),
            capture_output=True,
            check=False,
        )
        for sha in shas
        for path in paths
    ]
    return [blob.stdout for blob in shown if blob.returncode == 0]


def test_every_shipped_judge_version_is_replaced(tmp_path: Path) -> None:
    """A box on any judge prompt core ever shipped takes the current one at boot."""
    shipped = (code_dir() / _JUDGE).read_bytes()
    older = [blob for blob in _versions(_JUDGE) if blob != shipped]
    if not older:
        pytest.skip("this checkout's history has no older judge file (shallow?)")
    for number, blob in enumerate(older):
        home = tmp_path / f"home{number}"
        target = home / "classifiers/tool-approval.md"
        target.parent.mkdir(parents=True)
        target.write_bytes(blob)

        seeded = seed_instance(code_dir(), home, packages=("auto-tool-approval",))

        assert "classifiers/tool-approval.md" in seeded, number
        assert target.read_bytes() == shipped, number


def test_every_shipped_swarm_version_is_retired_for_squads(tmp_path: Path) -> None:
    """A box on any swarm skill core shipped loses it at boot; squads replaces it."""
    versions = _versions("core-skills/swarm/SKILL.md", "skills/swarm/SKILL.md")
    if not versions:
        pytest.skip("this checkout's history has no swarm skill (shallow?)")
    for number, blob in enumerate(versions):
        home = tmp_path / f"home{number}"
        target = home / "skills/swarm/SKILL.md"
        target.parent.mkdir(parents=True)
        target.write_bytes(blob)
        kept: list[tuple[str, Path | None]] = []

        seed_instance(code_dir(), home, kept=kept)

        assert not target.parent.exists(), number
        assert kept == [], number
        assert (home / "skills/squads/SKILL.md").exists(), number


def _swarm_history(code: Path) -> None:
    """Core shipped a swarm skill once and no longer does."""
    code.mkdir()
    subprocess.run(["git", "init", "-q"], cwd=code, check=True)
    _commit(code, "core-skills/swarm/SKILL.md", "older\n")
    _commit(code, "core-skills/swarm/SKILL.md", "current\n")
    (code / "core-skills/swarm/SKILL.md").unlink()


def test_an_unedited_swarm_copy_is_removed_and_its_other_files_stay(
    tmp_path: Path,
) -> None:
    code, home = tmp_path / "code", tmp_path / "home"
    _swarm_history(code)
    _write(home / "skills/swarm/SKILL.md", "older\n")
    _write(home / "skills/swarm/notes.md", "chief's notes\n")
    kept: list[tuple[str, Path | None]] = []

    seed_instance(code, home, kept=kept)

    assert not (home / "skills/swarm/SKILL.md").exists()
    assert (home / "skills/swarm/notes.md").read_text() == "chief's notes\n"
    assert kept == []


def test_an_edited_swarm_copy_is_kept_and_reported_once_as_retired(
    tmp_path: Path,
) -> None:
    code, home = tmp_path / "code", tmp_path / "home"
    _swarm_history(code)
    _write(home / "skills/swarm/SKILL.md", "chief's own edit\n")
    kept: list[tuple[str, Path | None]] = []

    seed_instance(code, home, kept=kept)

    assert (home / "skills/swarm/SKILL.md").read_text() == "chief's own edit\n"
    assert kept == [("skills/swarm/SKILL.md", None)]


def test_a_dropped_core_file_that_is_not_retired_stays(tmp_path: Path) -> None:
    code, home = tmp_path / "code", tmp_path / "home"
    code.mkdir()
    subprocess.run(["git", "init", "-q"], cwd=code, check=True)
    _commit(code, "core-skills/dropped/SKILL.md", "shipped\n")
    (code / "core-skills/dropped/SKILL.md").unlink()
    _write(home / "skills/dropped/SKILL.md", "shipped\n")
    kept: list[tuple[str, Path | None]] = []

    seed_instance(code, home, kept=kept)

    assert (home / "skills/dropped/SKILL.md").read_text() == "shipped\n"
    assert kept == []


def test_the_checkout_seeds_the_general_agent() -> None:
    general = AgentRegistry(code_dir() / "core-agents").get("general")
    assert general is not None
    assert general.invalid is None
    assert general.permission_groups == ()  # same as its chat
    assert general.tools == ()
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

    def sync(repo_url: str, at: Path, *args: object) -> Synced:
        cloned.append(at.resolve())
        return Synced("cloned")

    monkeypatch.setattr("chief.pkg.update.sync_clone", sync)
    monkeypatch.chdir(tmp_path)
    pkg_cli.main(["update"])
    assert cloned == [chief_home().resolve() / "data/packages"]


_JUDGE_V1 = (
    "---\nname: judge\ndescription: d\nlabels: [YES, NO]\n"
    "checks:\n  - name: a\n    question: Is a?\n---\nBody.\n"
)
_JUDGE_V2 = _JUDGE_V1.replace(
    "    question: Is a?\n", "    question: Is a?\n  - name: b\n    question: Is b?\n"
)


def _judge_home(tmp_path: Path) -> tuple[Path, Path]:
    """A checkout shipping judge v1, seeded into a fresh instance."""
    code, home = tmp_path / "code", tmp_path / "home"
    _write(code / "core-classifiers/judge.md", _JUDGE_V1)
    seed_instance(code, home)
    return code, home


def test_an_edited_classifier_keeps_its_wording_and_gains_the_new_checks(
    tmp_path: Path,
) -> None:
    code, home = _judge_home(tmp_path)
    _write(home / "classifiers/judge.md", _JUDGE_V1.replace("Is a?", "Is a, mine?"))
    _write(code / "core-classifiers/judge.md", _JUDGE_V2)
    kept: list[tuple[str, Path | None]] = []

    seeded = seed_instance(code, home, kept=kept)

    text = (home / "classifiers/judge.md").read_text()
    assert "Is a, mine?" in text and "Is b?" in text
    assert seeded == ["classifiers/judge.md"]
    assert kept == [("classifiers/judge.md", code / "core-classifiers/judge.md")]


def test_a_new_check_the_owner_deleted_is_not_added_back(tmp_path: Path) -> None:
    code, home = _judge_home(tmp_path)
    _write(code / "core-classifiers/judge.md", _JUDGE_V2)
    seed_instance(code, home)
    _write(home / "classifiers/judge.md", _JUDGE_V1.replace("Body", "Mine"))

    seed_instance(code, home, kept=[])

    assert "Is b?" not in (home / "classifiers/judge.md").read_text()


def test_an_edited_classifier_that_cannot_take_the_checks_still_boots(
    tmp_path: Path,
) -> None:
    code, home = _judge_home(tmp_path)
    broken = "---\nname: [unclosed\n---\nBody.\n"
    _write(home / "classifiers/judge.md", broken)
    _write(code / "core-classifiers/judge.md", _JUDGE_V2)
    kept: list[tuple[str, Path | None]] = []

    assert seed_instance(code, home, kept=kept) == []

    assert (home / "classifiers/judge.md").read_text() == broken
    assert kept == [("classifiers/judge.md", code / "core-classifiers/judge.md")]


def test_an_unedited_classifier_is_replaced_and_its_record_moves_on(
    tmp_path: Path,
) -> None:
    code, home = _judge_home(tmp_path)
    _write(code / "core-classifiers/judge.md", _JUDGE_V2)
    kept: list[tuple[str, Path | None]] = []

    assert seed_instance(code, home, kept=kept) == ["classifiers/judge.md"]

    assert (home / "classifiers/judge.md").read_text() == _JUDGE_V2
    assert kept == []
    record = load_records(home / "classifiers")["judge.md"]
    assert record.checks == ("a", "b")


def test_an_edited_classifier_not_in_utf8_boots_and_is_kept_as_it_is(
    tmp_path: Path,
) -> None:
    code, home = _judge_home(tmp_path)
    copy = home / "classifiers/judge.md"
    held = b"---\nname: judge\n# caf\xe9\n---\nBody.\n"
    copy.write_bytes(held)
    _write(code / "core-classifiers/judge.md", _JUDGE_V2)
    kept: list[tuple[str, Path | None]] = []

    assert seed_instance(code, home, kept=kept) == []

    assert copy.read_bytes() == held
    assert kept == [("classifiers/judge.md", code / "core-classifiers/judge.md")]


def test_an_edited_classifier_with_a_repeated_key_boots_and_is_kept_as_it_is(
    tmp_path: Path,
) -> None:
    """The loader takes such a file; the editor that would add core's check doesn't."""
    code, home = _judge_home(tmp_path)
    copy = home / "classifiers/judge.md"
    held = _JUDGE_V1.replace("name: judge\n", "name: judge\nname: judge\n")
    assert held != _JUDGE_V1
    _write(copy, held)
    _write(code / "core-classifiers/judge.md", _JUDGE_V2)
    kept: list[tuple[str, Path | None]] = []

    assert seed_instance(code, home, kept=kept) == []

    assert copy.read_text() == held
    assert kept == [("classifiers/judge.md", code / "core-classifiers/judge.md")]


def test_an_edit_of_the_version_already_seeded_is_not_reported(tmp_path: Path) -> None:
    """Core shipped nothing new, so this release did not keep the owner's wording."""
    code, home = _judge_home(tmp_path)
    copy = home / "classifiers/judge.md"
    _write(copy, _JUDGE_V1.replace("Is a?", "Is a, mine?"))
    kept: list[tuple[str, Path | None]] = []

    assert seed_instance(code, home, kept=kept) == []

    assert "Is a, mine?" in copy.read_text()
    assert kept == []


def test_a_new_check_added_to_an_edited_copy_is_recorded_until_settled(
    tmp_path: Path,
) -> None:
    code, home = _judge_home(tmp_path)
    copy = home / "classifiers/judge.md"
    _write(copy, _JUDGE_V1.replace("Is a?", "Is a, mine?"))
    _write(code / "core-classifiers/judge.md", _JUDGE_V2)
    seed_instance(code, home, kept=[])
    assert load_records(home / "classifiers")["judge.md"].added == ("b",)

    kept: list[tuple[str, Path | None]] = []
    assert seed_instance(code, home, kept=kept) == []

    assert copy.read_text().count("name: b") == 1
    assert load_records(home / "classifiers")["judge.md"].added == ("b",)
    assert kept == [("classifiers/judge.md", code / "core-classifiers/judge.md")]


def test_a_copy_the_owner_kept_is_not_reported_for_the_same_version(
    tmp_path: Path,
) -> None:
    code, home = _judge_home(tmp_path)
    _write(home / "classifiers/judge.md", _JUDGE_V1.replace("Is a?", "Is a, mine?"))
    _write(code / "core-classifiers/judge.md", _JUDGE_V2)
    seed_instance(code, home, kept=[])
    keep_mine(home / "classifiers", "judge.md", _JUDGE_V2)
    kept: list[tuple[str, Path | None]] = []

    assert seed_instance(code, home, kept=kept) == []

    assert kept == []
    assert load_records(home / "classifiers")["judge.md"].added == ()


def test_seeding_reads_and_writes_through_no_link(tmp_path: Path) -> None:
    code, home, away = tmp_path / "code", tmp_path / "home", tmp_path / "away"
    _write(code / "core-skills/self-edit/SKILL.md", "shipped\n")
    _write(code / "core-skills/other/SKILL.md", "shipped\n")
    _write(code / "core-agents/general.md", "shipped\n")
    _write(away / "kept", "kept\n")
    (home / "skills/self-edit").mkdir(parents=True)
    (home / "skills/self-edit/SKILL.md").symlink_to(away / "kept")
    (home / "skills/other").mkdir()
    (home / "skills/other/SKILL.md").symlink_to(away / "not-there")
    (home / "agents").symlink_to(away)

    # The agents' link is replaced first, so the core agent lands in a folder of ours.
    assert seed_instance(code, home) == ["agents/general.md"]

    assert not (home / "agents").is_symlink()
    assert [p.name for p in away.iterdir()] == ["kept"]
    assert (away / "kept").read_text() == "kept\n"


@pytest.mark.timeout(10)  # opening a pipe waits for a writer
@pytest.mark.parametrize("make", [os.mkfifo, Path.mkdir])
def test_seeding_and_loading_open_only_regular_files(
    tmp_path: Path, make: Callable[[Path], None]
) -> None:
    code, home = tmp_path / "code", tmp_path / "home"
    _write(code / "core-skills/self-edit/SKILL.md", "shipped\n")
    (home / "skills/self-edit").mkdir(parents=True)
    make(home / "skills/self-edit/SKILL.md")

    assert seed_instance(code, home) == []
    assert SkillLibrary(home / "skills").scan() == []


@pytest.mark.timeout(10)
def test_a_pipe_among_the_agents_is_not_opened(tmp_path: Path) -> None:
    os.mkfifo(tmp_path / "pipe.md")

    assert AgentRegistry(tmp_path).scan() == []


SOUL = "data/memory/Soul.md"


def test_a_missing_soul_is_seeded(tmp_path: Path) -> None:
    code, home = tmp_path / "code", tmp_path / "home"
    _write(code / "core-memory/Soul.md", "starter\n")

    assert seed_instance(code, home) == [SOUL]
    assert (home / SOUL).read_text() == "starter\n"
    assert seed_instance(code, home) == []


@pytest.mark.parametrize("held", ["the owner's\n", ""])
def test_an_existing_soul_is_never_changed(tmp_path: Path, held: str) -> None:
    """Not even an older starter, and an empty one means no Soul."""
    code, home = tmp_path / "code", tmp_path / "home"
    code.mkdir()
    subprocess.run(["git", "init", "-q"], cwd=code, check=True)
    _commit(code, "core-memory/Soul.md", held)
    _commit(code, "core-memory/Soul.md", "newer starter\n")
    _write(home / SOUL, held)

    assert seed_instance(code, home) == []
    assert (home / SOUL).read_text() == held


def test_the_soul_is_not_seeded_through_a_link(tmp_path: Path) -> None:
    code, home, elsewhere = (tmp_path / n for n in ("code", "home", "elsewhere"))
    _write(code / "core-memory/Soul.md", "starter\n")
    elsewhere.mkdir()
    (home / "data").mkdir(parents=True)
    (home / "data/memory").symlink_to(elsewhere)

    assert seed_instance(code, home) == []
    assert not list(elsewhere.iterdir())


def test_a_file_where_the_soul_folder_goes_does_not_stop_boot(tmp_path: Path) -> None:
    code, home = tmp_path / "code", tmp_path / "home"
    _write(code / "core-memory/Soul.md", "starter\n")
    _write(home / "data/memory", "in the way\n")

    assert seed_instance(code, home) == []


def test_every_soul_package_skill_is_replaced_by_cores(tmp_path: Path) -> None:
    """A box with the soul package keeps one soul skill, now core's."""
    shipped = (code_dir() / "core-skills/soul/SKILL.md").read_bytes()
    versions = _versions("packages/soul/skills/soul/SKILL.md")
    if not versions:
        pytest.skip("this checkout's history has no soul package (shallow?)")
    for number, blob in enumerate(versions):
        home = tmp_path / f"home{number}"
        target = home / "skills/soul/SKILL.md"
        target.parent.mkdir(parents=True)
        target.write_bytes(blob)
        _write(home / SOUL, "who I am\n")

        seed_instance(code_dir(), home)

        assert target.read_bytes() == shipped, number
        assert (home / SOUL).read_text() == "who I am\n"
        named = [s for s in SkillLibrary(home / "skills").scan() if s.name == "soul"]
        assert len(named) == 1


def test_an_edited_soul_skill_is_kept(tmp_path: Path) -> None:
    home = tmp_path / "home"
    _write(home / "skills/soul/SKILL.md", "the owner's own soul skill\n")

    seed_instance(code_dir(), home)

    assert (home / "skills/soul/SKILL.md").read_text() == (
        "the owner's own soul skill\n"
    )
