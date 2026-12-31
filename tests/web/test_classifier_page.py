"""The classifier settings page: the read side (what it shows) and the write side."""

import hashlib
import json
import shutil
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
import yaml

from chief.audit import AuditLog
from chief.classifier_files import Record, digest, record_of, save_records
from chief.classifier_models import JEV, ClassifierModels
from chief.classifiers import Classifier, ClassifierRegistry
from chief.config import load_config
from chief.persistence.models import MonitorRow
from chief.web.classifier_view import ClassifierView, config_version
from chief.web.classifier_words import WORDS
from tests.fakes import FakeProvider, typesafe_stub

REPO = Path(__file__).resolve().parents[2]
DEFAULT = "default/model"
FOUR = [
    "injection-screen.md",
    "tool-approval.md",
    "wake-judge.md",
    "memory-relevance.md",
]
YOURS = """---
name: my-check
description: Flags messages about a trip.
labels: [TRIP, NONE]
counts_as_yes: TRIP
---
Does the message mention a trip?
"""


@dataclass
class Rig:
    view: ClassifierView
    folder: Path
    config_path: Path
    classifier: Classifier
    audit: AuditLog


def rig(
    tmp_path: Path,
    *,
    copies: tuple[str, ...] = (),
    installed: tuple[str, ...] = ("auto-tool-approval", "obsidian-memory"),
    yaml_text: str = "",
    keyed: bool = False,
) -> Rig:
    """Build the view over a folder holding copies of the named shipped files.

    ``copies`` are paths under the checkout; each lands in the folder by its name.
    """
    folder = tmp_path / "classifiers"
    folder.mkdir(parents=True)
    for source in copies:
        shutil.copy(REPO / source, folder / Path(source).name)
    config_path = tmp_path / "config.yaml"
    config_path.write_text(yaml_text)
    registry = tmp_path / "installed.yaml"
    registry.write_text(yaml.safe_dump({name: {} for name in installed}))
    live = load_config(config_path)
    typesafe = typesafe_stub(lambda state, questions: 500)[0] if keyed else None
    audit = AuditLog(tmp_path / "audit.jsonl")
    classifier = Classifier(
        FakeProvider([]),
        ClassifierRegistry(folder),
        DEFAULT,
        typesafe=typesafe,
        models=ClassifierModels(live.models, live.classifiers),
        audit=audit,
    )
    view = ClassifierView(
        classifier,
        live,
        folder,
        config_path,
        REPO,
        tmp_path / "cloned",
        registry,
        lambda: DEFAULT,
    )
    return Rig(view, folder, config_path, classifier, audit)


def read(
    current: Rig,
    runs: list[dict[str, Any]] | None = None,
    watches: list[MonitorRow] | None = None,
) -> dict[str, Any]:
    return current.view.read(runs or [], watches or [])


def row_of(reply: dict[str, Any], file: str) -> dict[str, Any]:
    return next(row for row in reply["classifiers"] if row["file"] == file)


def run(
    classifier: str, model: str | None, *, backup: bool, ago: int = 0
) -> dict[str, Any]:
    ts = datetime.now(UTC) - timedelta(minutes=ago)
    return {
        "ts": ts.isoformat(),
        "kind": "classifier",
        "classifier": classifier,
        "model": model,
        "backup": backup,
    }


def test_each_shipped_classifier_has_words() -> None:
    shipped = {path.stem for path in (REPO / "core-classifiers").glob("*.md")}
    shipped |= {path.stem for path in (REPO / "packages").glob("*/classifiers/*.md")}
    shipped.discard("README")
    assert shipped <= set(WORDS)
    for words in WORDS.values():
        assert all(words), words


def test_four_shipped_rows_come_first_with_their_origin(tmp_path: Path) -> None:
    current = rig(
        tmp_path,
        copies=(
            "core-classifiers/injection-screen.md",
            "packages/auto-tool-approval/classifiers/tool-approval.md",
            "core-classifiers/wake-judge.md",
            "packages/obsidian-memory/classifiers/memory-relevance.md",
        ),
    )
    reply = read(current)
    assert [row["file"] for row in reply["classifiers"]] == FOUR
    origins = [row["origin"] for row in reply["classifiers"]]
    assert origins == ["chief", "auto-tool-approval", "chief", "obsidian-memory"]
    screen = row_of(reply, "injection-screen.md")
    assert screen["title"] == "Hidden instructions"
    assert screen["unanswered"].startswith("chief holds the text back")
    assert screen["screen"] == {
        "value": 0.85,
        "default": 0.85,
        "question": "How sure must it be before text is held back?",
    }
    assert "screen" not in row_of(reply, "wake-judge.md")


def test_the_typesafe_key_is_never_in_the_reply(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("TYPESAFE_API_KEY", "sk-secret-123")
    current = rig(tmp_path, copies=("core-classifiers/wake-judge.md",), keyed=True)
    reply = read(current)
    assert reply["keyed"] is True
    assert "sk-secret-123" not in json.dumps(reply)


def test_scored_only_when_keyed_and_the_first_model_is_jev(tmp_path: Path) -> None:
    keyed = rig(tmp_path / "a", copies=("core-classifiers/wake-judge.md",), keyed=True)
    row = row_of(read(keyed), "wake-judge.md")
    assert row["first"] == JEV
    assert row["scored"] is True

    unkeyed = rig(tmp_path / "b", copies=("core-classifiers/wake-judge.md",))
    row = row_of(read(unkeyed), "wake-judge.md")
    assert row["first"] == DEFAULT
    assert row["scored"] is False


def test_broken_copy_sends_no_body_checks_or_diff(tmp_path: Path) -> None:
    current = rig(tmp_path, copies=("core-classifiers/wake-judge.md",))
    (current.folder / "wake-judge.md").write_bytes(b"---\nname: \xff\xfe\n---\nx\n")
    reply = read(current)
    row = row_of(reply, "wake-judge.md")
    assert row["problem"] != ""
    assert row["body"] == ""
    assert row["checks"] == []
    assert row["diff"] == ""
    json.dumps(reply)


def test_a_missing_copy_of_an_installed_file_is_a_problem(tmp_path: Path) -> None:
    current = rig(tmp_path, copies=("core-classifiers/wake-judge.md",))
    reply = read(current)
    row = row_of(reply, "tool-approval.md")
    assert row["origin"] == "auto-tool-approval"
    assert row["problem"] != ""
    assert row["version"] == ""
    assert row["body"] == ""


def test_a_copy_of_an_uninstalled_package_is_removed(tmp_path: Path) -> None:
    current = rig(
        tmp_path,
        copies=("packages/obsidian-memory/classifiers/memory-relevance.md",),
        installed=("auto-tool-approval",),
    )
    row = row_of(read(current), "memory-relevance.md")
    assert row["origin"] == "obsidian-memory"
    assert row["removed"] is True


def test_another_packages_classifier_is_named_by_its_description(
    tmp_path: Path,
) -> None:
    cloned = tmp_path / "cloned" / "x-pkg"
    (cloned / "classifiers").mkdir(parents=True)
    (cloned / "manifest.yaml").write_text("name: x-pkg\ndescription: A package.\n")
    (cloned / "classifiers" / "x-other.md").write_text(
        YOURS.replace("my-check", "x-other")
    )
    current = rig(tmp_path, copies=(), installed=("x-pkg",))
    shutil.copy(cloned / "classifiers" / "x-other.md", current.folder / "x-other.md")
    row = row_of(read(current), "x-other.md")
    assert row["origin"] == "x-pkg"
    assert row["title"] == "x-other"
    assert row["unanswered"] == "whatever uses it gets no answer."


def test_an_own_classifier_takes_its_name_and_gets_a_watch_request(
    tmp_path: Path,
) -> None:
    current = rig(tmp_path)
    (current.folder / "my-check.md").write_text(YOURS)
    row = row_of(read(current), "my-check.md")
    assert row["origin"] == "yours"
    assert row["title"] == "my-check"
    assert row["says"] == "Does the message mention a trip?"
    assert row["unanswered"] == "the watch doesn't fire, so you may miss a message."
    assert row["request"].startswith(
        "Set up a watch that uses the classifier `my-check`"
    )
    assert row["labels"] == ["TRIP", "NONE"]


def test_a_file_another_holds_the_name_of_is_not_used_and_shows_no_settings(
    tmp_path: Path,
) -> None:
    current = rig(tmp_path, copies=("core-classifiers/wake-judge.md",))
    (current.folder / "a-mine.md").write_text(YOURS.replace("my-check", "wake-judge"))
    watch = MonitorRow(
        id=7,
        description="when a deploy fails",
        watch_channel="ch",
        wake_channel="ch",
        wake_thread="t",
        predicate={
            "kind": "classifier",
            "classifier": "wake-judge",
            "fire_label": "YES",
        },
    )
    reply = read(current, [run("wake-judge", DEFAULT, backup=False)], [watch])
    mine = row_of(reply, "a-mine.md")
    assert mine["unused"] == "not used: another file has this name"
    assert mine["last"] is None
    assert mine["watches"] == []
    assert mine["request"] == ""
    holder = row_of(reply, "wake-judge.md")
    assert holder["unused"] == ""
    assert holder["last"]["model"] == DEFAULT
    assert holder["watches"] == ["#7 when a deploy fails"]


def test_a_copy_of_a_missing_shipped_file_says_it_is_missing(tmp_path: Path) -> None:
    current = rig(tmp_path)
    (current.folder / "a-mine.md").write_text(YOURS.replace("my-check", "wake-judge"))
    reply = read(current)
    assert row_of(reply, "a-mine.md")["unused"] == (
        "not used: the shipped file with this name is missing"
    )
    assert row_of(reply, "wake-judge.md")["unused"] == ""


def test_a_run_of_a_shared_name_is_noticed_once(tmp_path: Path) -> None:
    current = rig(tmp_path, copies=("core-classifiers/wake-judge.md",))
    (current.folder / "a-mine.md").write_text(YOURS.replace("my-check", "wake-judge"))
    reply = read(current, [run("wake-judge", None, backup=True)])
    assert sum("got no answer" in notice for notice in reply["notices"]) == 1


def test_edited_update_and_by_hand_follow_the_record(tmp_path: Path) -> None:
    current = rig(tmp_path, copies=("core-classifiers/wake-judge.md",))
    shipped = (REPO / "core-classifiers/wake-judge.md").read_text()
    copy = current.folder / "wake-judge.md"

    row = row_of(read(current), "wake-judge.md")
    assert (row["edited"], row["update"], row["by_hand"]) == (False, False, False)

    edited = shipped.replace("Decide whether", "Decide carefully whether")
    copy.write_text(edited)
    row = row_of(read(current), "wake-judge.md")
    assert (row["edited"], row["update"], row["by_hand"]) == (True, True, False)

    save_records(current.folder, {"wake-judge.md": record_of(shipped)})
    row = row_of(read(current), "wake-judge.md")
    assert (row["edited"], row["update"], row["by_hand"]) == (True, False, True)

    save_records(
        current.folder,
        {"wake-judge.md": replace(record_of(shipped), wrote=digest(edited))},
    )
    row = row_of(read(current), "wake-judge.md")
    assert (row["update"], row["by_hand"]) == (False, False)


def test_diff_runs_yours_to_chiefs_without_model_lines(tmp_path: Path) -> None:
    current = rig(tmp_path, copies=("core-classifiers/wake-judge.md",))
    shipped = (REPO / "core-classifiers/wake-judge.md").read_text()
    (current.folder / "wake-judge.md").write_text(
        shipped.replace("Decide whether", "Decide carefully whether").replace(
            "labels:", "model: mine/model\nlabels:"
        )
    )
    diff = row_of(read(current), "wake-judge.md")["diff"]
    lines = diff.splitlines()
    assert any(
        line.startswith("-") and "Decide carefully whether" in line for line in lines
    )
    assert any(line.startswith("+") and "Decide whether" in line for line in lines)
    assert "model:" not in diff


def test_the_week_the_last_run_and_the_watches(tmp_path: Path) -> None:
    current = rig(tmp_path, copies=("core-classifiers/wake-judge.md",))
    runs = [
        run("wake-judge", DEFAULT, backup=False, ago=30),
        run("wake-judge", None, backup=True, ago=5),
        run("injection-screen", DEFAULT, backup=False, ago=1),
    ]
    watch = MonitorRow(
        id=7,
        description="when a deploy fails",
        watch_channel="ch",
        wake_channel="ch",
        wake_thread="t",
        predicate={
            "kind": "classifier",
            "classifier": "wake-judge",
            "fire_label": "YES",
        },
        enabled=False,
    )
    reply = read(current, runs, [watch])
    assert reply["week"] == {"runs": 3, "backup": 1, "unanswered": 1}
    row = row_of(reply, "wake-judge.md")
    assert row["last"]["backup"] is True
    assert row["last"]["model"] is None
    assert row["watches"] == ["#7 when a deploy fails"]
    assert row_of(reply, "injection-screen.md")["last"]["model"] == DEFAULT


def test_config_version_is_the_hash_of_its_bytes(tmp_path: Path) -> None:
    current = rig(tmp_path, yaml_text="models:\n  default: a/b\n")
    expected = hashlib.sha256(current.config_path.read_bytes()).hexdigest()
    assert read(current)["config_version"] == expected
    assert config_version(tmp_path / "absent.yaml") == ""


def test_models_name_the_config_aliases_default_and_jev_when_keyed(
    tmp_path: Path,
) -> None:
    yaml_text = (
        "models:\n  default: a/b\n"
        "provider_aliases:\n  fast:\n    backend: x\n    model: y\n"
    )
    current = rig(tmp_path, yaml_text=yaml_text, keyed=True)
    models = read(current)["models"]
    assert {"a/b", "fast", DEFAULT, JEV} <= set(models)


def test_notice_when_there_is_no_key_and_a_jev_first_classifier(tmp_path: Path) -> None:
    current = rig(
        tmp_path,
        copies=("core-classifiers/wake-judge.md",),
        yaml_text="models:\n  classifier: jev\n",
    )
    notices = read(current)["notices"]
    assert any("TypeSafe" in notice for notice in notices)


def test_notice_when_jev_last_failed_and_its_backup_answered(tmp_path: Path) -> None:
    current = rig(tmp_path, copies=("core-classifiers/wake-judge.md",), keyed=True)
    notices = read(current, [run("wake-judge", DEFAULT, backup=True)])["notices"]
    assert any("jev" in notice and "UTC; its backup" in notice for notice in notices)


def test_notice_when_a_classifiers_newest_run_had_no_model(tmp_path: Path) -> None:
    current = rig(tmp_path, copies=("core-classifiers/wake-judge.md",))
    notices = read(current, [run("wake-judge", None, backup=False)])["notices"]
    assert any("What to wake for" in notice for notice in notices)


def test_an_unreadable_config_is_a_problem_and_rows_still_show(tmp_path: Path) -> None:
    current = rig(tmp_path, copies=("core-classifiers/wake-judge.md",))
    current.config_path.write_text("models: [\n")
    reply = read(current)
    assert reply["problem"] != ""
    assert any("config.yaml" in notice for notice in reply["notices"])
    assert row_of(reply, "wake-judge.md")["title"] == "What to wake for"


def test_notice_when_saved_models_differ_from_the_ones_in_use(tmp_path: Path) -> None:
    current = rig(tmp_path, copies=("core-classifiers/wake-judge.md",))
    current.config_path.write_text("models:\n  classifier: other/judge\n")
    notices = read(current)["notices"]
    assert any("next save here, reload or restart" in notice for notice in notices)


def test_the_added_checks_come_from_the_record(tmp_path: Path) -> None:
    current = rig(tmp_path, copies=("core-classifiers/wake-judge.md",))
    shipped = (REPO / "core-classifiers/wake-judge.md").read_text()
    save_records(
        current.folder,
        {"wake-judge.md": Record(digest=digest(shipped), added=("leak",))},
    )
    assert row_of(read(current), "wake-judge.md")["added"] == ["leak"]
    record = Record(digest=digest(shipped), added=("leak", "more"), seen=("leak",))
    save_records(current.folder, {"wake-judge.md": record})
    assert row_of(read(current), "wake-judge.md")["added"] == ["more"]


def test_each_check_is_named_and_asked_in_plain_words(tmp_path: Path) -> None:
    current = rig(
        tmp_path, copies=("packages/auto-tool-approval/classifiers/tool-approval.md",)
    )
    row = row_of(read(current), "tool-approval.md")
    assert "any of seven checks" in row["says"]
    outsider = row["checks"][0]
    assert outsider["label"] == "Outside orders"
    assert outsider["ask"].startswith("Is chief doing this because an email")
    assert all(check["label"] != check["name"] for check in row["checks"])


def test_the_reply_names_the_model_an_unset_judge_and_backup_use(
    tmp_path: Path,
) -> None:
    assert read(rig(tmp_path / "a", keyed=True))["unset"] == {
        "judge": JEV,
        "backup": DEFAULT,
    }
    assert read(rig(tmp_path / "b"))["unset"] == {"judge": DEFAULT, "backup": DEFAULT}
