"""Classifier files: the owner's copies beside core's shipped text."""

import json
import os
from datetime import UTC, datetime
from pathlib import Path

import pytest
from ruamel.yaml.comments import CommentedMap

from chief import classifier_files as cf
from chief.classifier_defs import LabelSafeLoader
from chief.classifier_files import Record, StaleVersion
from chief.config.write import pinned
from chief.frontmatter import FrontmatterError, parse

WAKE = (
    "---\n"
    "name: wake-judge\n"
    "description: Yes/no judgment.\n"
    "labels: [YES, NO]\n"
    "---\n"
    "You judge whether an instruction is satisfied.\n"
)
# A model line sits at the frontmatter's end, where ``with_model_of`` puts one.
WITH_MODEL = WAKE.replace("labels: [YES, NO]\n", "labels: [YES, NO]\nmodel: haiku\n")
RETITLED = WAKE.replace("Yes/no", "Yes or no")
RETITLED_MODEL = RETITLED.replace(
    "labels: [YES, NO]\n", "labels: [YES, NO]\nmodel: haiku\n"
)
CHECKED = (
    "---\n"
    "name: tool\n"
    "description: d\n"
    "labels: [YES, NO]\n"
    "checks:\n"
    "  - name: outsider\n"
    "    # the owner's own note\n"
    "    question: Is it outside?\n"
    "---\n"
    "Body.\n"
)
NOW = datetime(2026, 12, 30, 20, 5, 0, tzinfo=UTC)


def _home(tmp_path: Path) -> Path:
    home = tmp_path / "home"
    (home / "classifiers").mkdir(parents=True)
    return home


def test_split_model_takes_the_model_line_out_of_the_head() -> None:
    rest, line, after = cf.split_model(WITH_MODEL)

    assert line == "model: haiku\n"
    assert "model" not in rest
    assert after == "---\nYou judge whether an instruction is satisfied.\n"
    assert cf.split_model(WAKE)[1] == ""
    assert cf.split_model("no head") == ("no head", "", "")


def test_a_shipped_text_takes_the_held_model_line_or_none() -> None:
    assert cf.with_model_of(WITH_MODEL, RETITLED) == RETITLED_MODEL
    assert cf.with_model_of(WAKE, WITH_MODEL) == WAKE


def test_a_copy_differing_only_in_its_model_line_is_no_edit(tmp_path: Path) -> None:
    copy = tmp_path / "wake.md"
    copy.write_text(WITH_MODEL)

    assert cf.differs_only_in_model(copy, WAKE)
    assert not cf.differs_only_in_model(copy, RETITLED)


def test_the_digest_and_version_tell_what_an_edit_is() -> None:
    assert cf.digest(WAKE) == cf.digest(WITH_MODEL)
    assert cf.digest(WAKE) != cf.digest(RETITLED)
    assert cf.version_of(WAKE) != cf.version_of(WITH_MODEL)


def test_records_start_empty_and_round_trip_privately(tmp_path: Path) -> None:
    home = _home(tmp_path)
    assert cf.load_records(home) == {}

    cf.save_records(home, {"wake-judge.md": Record(digest=cf.digest(WAKE))})

    assert cf.load_records(home) == {"wake-judge.md": Record(digest=cf.digest(WAKE))}
    path = home / "classifiers" / ".chief-shipped.json"
    assert json.loads(path.read_text()) == {
        "wake-judge.md": {"digest": cf.digest(WAKE), "checks": []}
    }
    assert path.stat().st_mode & 0o777 == 0o600


def test_an_edit_is_judged_against_the_record() -> None:
    assert cf.edited(RETITLED, None)
    assert not cf.edited(WAKE, Record(digest=cf.digest(WAKE)))
    assert not cf.edited(WITH_MODEL, Record(digest=cf.digest(WAKE)))
    assert cf.edited(RETITLED, Record(digest=cf.digest(WAKE)))


def test_rewrite_changes_the_head_it_is_given_and_keeps_comments_and_body() -> None:
    def change(document: CommentedMap) -> None:
        document["description"] = pinned("Yes or no.")

    out = cf.rewrite(CHECKED, change)

    assert "# the owner's own note" in out
    assert out.endswith("---\nBody.\n")
    assert parse(out, LabelSafeLoader)[0]["description"] == "Yes or no."


def test_rewrite_refuses_a_value_the_loader_reads_as_another_type() -> None:
    def change(document: CommentedMap) -> None:
        document["description"] = "9:30"  # YAML 1.1 reads an int; 1.2 a string

    with pytest.raises(ValueError):
        cf.rewrite(WAKE, change)


def test_rewrite_refuses_a_text_without_frontmatter() -> None:
    with pytest.raises(FrontmatterError):
        cf.rewrite("no head", lambda document: None)


def test_add_new_checks_appends_only_the_checks_the_file_lacks() -> None:
    shipped = CHECKED.replace(
        "    question: Is it outside?\n",
        "    question: Is it outside?\n  - name: fresh\n    question: Is it new?\n",
    )

    out = cf.add_new_checks(CHECKED, shipped)

    meta = parse(out, LabelSafeLoader)[0]
    assert [check["name"] for check in meta["checks"]] == ["outsider", "fresh"]
    assert "# the owner's own note" in out
    assert cf.add_new_checks(CHECKED, CHECKED) == CHECKED


def test_a_check_the_owner_has_seen_is_not_added_again() -> None:
    shipped = CHECKED.replace(
        "    question: Is it outside?\n",
        "    question: Is it outside?\n  - name: gone\n    question: Is it gone?\n",
    )

    out = cf.add_new_checks(CHECKED, shipped, seen=("gone",))

    assert [c["name"] for c in parse(out, LabelSafeLoader)[0]["checks"]] == ["outsider"]


def test_keep_mine_takes_the_shipped_version_as_the_record_and_keeps_the_file(
    tmp_path: Path,
) -> None:
    home = _home(tmp_path)
    (home / "classifiers" / "wake-judge.md").write_text(RETITLED)

    cf.keep_mine(home, "wake-judge.md", WAKE)

    assert (home / "classifiers" / "wake-judge.md").read_text() == RETITLED
    assert cf.load_records(home)["wake-judge.md"] == Record(digest=cf.digest(WAKE))


def test_add_new_checks_adds_a_checks_list_the_file_lacks() -> None:
    shipped = WAKE.replace(
        "labels:", "checks:\n  - name: fresh\n    question: Q?\nlabels:"
    )

    out = cf.add_new_checks(WAKE, shipped)

    assert parse(out, LabelSafeLoader)[0]["checks"] == [
        {"name": "fresh", "question": "Q?"}
    ]


def test_keep_copy_writes_the_owner_copy_under_kept_with_a_utc_stamp(
    tmp_path: Path,
) -> None:
    home = _home(tmp_path)

    first = cf.keep_copy(home, "wake-judge.md", RETITLED, now=NOW)
    second = cf.keep_copy(home, "wake-judge.md", WAKE, now=NOW)

    assert first == home / "classifiers" / "kept" / "wake-judge.20261230T200500Z.md"
    assert first.read_text() == RETITLED
    assert second != first and second.read_text() == WAKE
    assert first.stat().st_mode & 0o777 == 0o600


def test_restore_keeps_the_owner_copy_and_lays_down_the_shipped_text(
    tmp_path: Path,
) -> None:
    home = _home(tmp_path)
    (home / "classifiers" / "wake-judge.md").write_text(RETITLED_MODEL)

    kept = cf.restore(home, "wake-judge.md", WAKE, now=NOW)

    assert kept is not None and kept.read_text() == RETITLED_MODEL
    assert (home / "classifiers" / "wake-judge.md").read_text() == WITH_MODEL
    assert cf.load_records(home)["wake-judge.md"] == Record(digest=cf.digest(WAKE))


def test_restore_of_a_copy_already_shipped_keeps_nothing(tmp_path: Path) -> None:
    home = _home(tmp_path)
    (home / "classifiers" / "wake-judge.md").write_text(WAKE)

    assert cf.restore(home, "wake-judge.md", WAKE, now=NOW) is None
    assert not (home / "classifiers" / "kept").exists()


def test_custom_text_quotes_every_value_and_re_parses() -> None:
    text = cf.custom_text(
        {
            "name": "memo",
            "description": "Is it: a memo?",
            "labels": ["YES", "NO"],
            "checks": [{"name": "c", "question": "Is it: bad?"}],
        },
        "Judge it.\n",
    )

    meta, body = parse(text, LabelSafeLoader)
    assert meta == {
        "name": "memo",
        "description": "Is it: a memo?",
        "labels": ["YES", "NO"],
        "checks": [{"name": "c", "question": "Is it: bad?"}],
    }
    assert body == "\nJudge it.\n"


def test_custom_text_refuses_a_definition_with_no_name() -> None:
    with pytest.raises(ValueError, match="name"):
        cf.custom_text({"description": "d", "labels": ["YES", "NO"]}, "Body.")


def test_save_text_refuses_a_missing_or_stale_version(tmp_path: Path) -> None:
    home = _home(tmp_path)
    path = home / "classifiers" / "wake-judge.md"
    path.write_text(WAKE)

    with pytest.raises(ValueError, match="version"):
        cf.save_text(home, "wake-judge.md", RETITLED, version="")
    with pytest.raises(StaleVersion):
        cf.save_text(home, "wake-judge.md", RETITLED, version="old")
    assert path.read_text() == WAKE

    cf.save_text(home, "wake-judge.md", RETITLED, version=cf.version_of(WAKE))
    assert path.read_text() == RETITLED
    assert cf.load_records(home) == {}


def test_a_save_replaces_a_symlink_rather_than_writing_through(tmp_path: Path) -> None:
    home = _home(tmp_path)
    target = tmp_path / "elsewhere.md"
    target.write_text(WAKE)
    link = home / "classifiers" / "wake-judge.md"
    os.symlink(target, link)

    cf.save_text(home, "wake-judge.md", RETITLED, version=cf.version_of(WAKE))

    assert not link.is_symlink()
    assert link.read_text() == RETITLED
    assert target.read_text() == WAKE
