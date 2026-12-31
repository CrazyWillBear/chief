"""Classifier files: the owner's copies beside core's shipped text."""

import json
import os
from datetime import UTC, datetime
from pathlib import Path

import pytest
from ruamel.yaml.comments import CommentedMap

from chief import classifier_files as cf
from chief.classifier_defs import ClassifierRegistry, LabelSafeLoader
from chief.classifier_files import Record, StaleVersion
from chief.config.write import pinned
from chief.frontmatter import FrontmatterError, parse
from chief.pkg import Package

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


def _folder(tmp_path: Path) -> Path:
    folder = tmp_path / "home" / "classifiers"
    folder.mkdir(parents=True)
    return folder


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
    folder = _folder(tmp_path)
    assert cf.load_records(folder) == {}

    cf.save_records(folder, {"wake-judge.md": Record(digest=cf.digest(WAKE))})

    assert cf.load_records(folder) == {"wake-judge.md": Record(digest=cf.digest(WAKE))}
    path = folder / ".chief-shipped.json"
    assert json.loads(path.read_text()) == {
        "wake-judge.md": {"digest": cf.digest(WAKE), "checks": []}
    }
    assert path.stat().st_mode & 0o777 == 0o600


def test_a_record_keeps_what_the_page_wrote_and_what_was_added(tmp_path: Path) -> None:
    folder = _folder(tmp_path)
    record = Record(digest="d", checks=("a", "b"), wrote="w", added=("b",), seen=("b",))

    cf.save_records(folder, {"x.md": record})

    assert cf.load_records(folder) == {"x.md": record}


def test_a_corrupt_record_file_reads_as_none(tmp_path: Path) -> None:
    folder = _folder(tmp_path)
    (folder / ".chief-shipped.json").write_text("[1, 2]")

    assert cf.load_records(folder) == {}


def test_an_older_or_damaged_record_without_seen_still_loads(tmp_path: Path) -> None:
    folder = _folder(tmp_path)
    path = folder / ".chief-shipped.json"
    older = {"digest": "d", "checks": ["a"], "wrote": "w", "added": ["a"]}
    path.write_text(json.dumps({"x.md": older}))
    assert cf.load_records(folder) == {
        "x.md": Record(digest="d", checks=("a",), wrote="w", added=("a",))
    }

    path.write_text(json.dumps({"x.md": older})[:-5])
    assert cf.load_records(folder) == {}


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


def test_with_body_keeps_the_frontmatter_bytes_and_takes_the_new_body() -> None:
    head = CHECKED[: CHECKED.index("\nBody.")]

    out = cf.with_body(CHECKED, "\nNew body, with a --- rule.\n")

    assert out == head + "\nNew body, with a --- rule.\n"
    assert parse(out, LabelSafeLoader)[1] == "\nNew body, with a --- rule.\n"


def test_with_body_puts_a_bare_body_on_its_own_lines() -> None:
    head = CHECKED[: CHECKED.index("\nBody.")]

    assert cf.with_body(CHECKED, "New body.") == head + "\nNew body.\n"


def test_with_body_refuses_a_text_without_frontmatter() -> None:
    with pytest.raises(FrontmatterError):
        cf.with_body("no head", "body")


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


def test_checks_without_a_text_name_are_ignored_not_fatal() -> None:
    odd = CHECKED.replace("  - name: outsider", "  - name: [outsider]")
    shipped = CHECKED.replace(
        "    question: Is it outside?\n",
        "    question: Is it outside?\n  - name: fresh\n    question: Is it new?\n",
    )

    assert cf.check_names(odd) == ()
    assert cf.check_names(cf.add_new_checks(odd, shipped)) == ("outsider", "fresh")


def test_checks_the_copy_cannot_take_are_refused_not_broken() -> None:
    not_a_list = CHECKED.replace(
        "checks:\n  - name: outsider\n    # the owner's own note\n"
        "    question: Is it outside?\n",
        "checks: nope\n",
    )
    shipped = CHECKED.replace(
        "    question: Is it outside?\n",
        "    question: Is it outside?\n  - name: fresh\n    question: Is it new?\n",
    )

    with pytest.raises(ValueError):
        cf.add_new_checks(not_a_list, shipped)


def test_take_new_checks_records_what_it_added_once() -> None:
    shipped = CHECKED.replace(
        "    question: Is it outside?\n",
        "    question: Is it outside?\n  - name: fresh\n    question: Is it new?\n",
    )

    text, record = cf.take_new_checks(CHECKED, shipped, None)

    assert [c["name"] for c in parse(text, LabelSafeLoader)[0]["checks"]] == [
        "outsider",
        "fresh",
    ]
    assert record == Record(digest="", checks=("outsider", "fresh"), added=("fresh",))
    again, record = cf.take_new_checks(text, shipped, record)
    assert again == text
    assert record.added == ("fresh",)
    settled = Record(digest="", added=("fresh",), seen=("fresh",))
    assert cf.take_new_checks(text, shipped, settled)[1].seen == ("fresh",)


def test_seeing_an_added_check_keeps_what_the_notice_says(tmp_path: Path) -> None:
    folder = _folder(tmp_path)
    cf.save_records(folder, {"x.md": Record(digest="d", added=("a", "b"))})

    cf.see_added(folder, "x.md")

    assert cf.load_records(folder)["x.md"] == Record(
        digest="d", added=("a", "b"), seen=("a", "b")
    )


def test_keep_mine_takes_the_shipped_version_as_the_record_and_keeps_the_file(
    tmp_path: Path,
) -> None:
    folder = _folder(tmp_path)
    (folder / "wake-judge.md").write_text(RETITLED)

    cf.keep_mine(folder, "wake-judge.md", WAKE)

    assert (folder / "wake-judge.md").read_text() == RETITLED
    assert cf.load_records(folder)["wake-judge.md"] == Record(
        digest=cf.digest(WAKE), wrote=cf.digest(RETITLED)
    )


def test_keep_mine_adds_a_new_check_and_clears_the_notice(tmp_path: Path) -> None:
    folder = _folder(tmp_path)
    shipped = CHECKED.replace(
        "    question: Is it outside?\n",
        "    question: Is it outside?\n  - name: fresh\n    question: Is it new?\n",
    )
    (folder / "tool.md").write_text(CHECKED)
    cf.save_records(folder, {"tool.md": Record(digest="old", checks=("outsider",))})

    cf.keep_mine(folder, "tool.md", shipped)

    assert "fresh" in cf.check_names((folder / "tool.md").read_text())
    assert cf.load_records(folder)["tool.md"].added == ()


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
    folder = _folder(tmp_path)

    first = cf.keep_copy(folder, "wake-judge.md", RETITLED, now=NOW)
    second = cf.keep_copy(folder, "wake-judge.md", WAKE, now=NOW)

    assert first == folder / "kept" / "wake-judge.20261230T200500Z.md"
    assert first.read_text() == RETITLED
    assert second != first and second.read_text() == WAKE
    assert first.stat().st_mode & 0o777 == 0o600


def test_restore_keeps_the_owner_copy_and_lays_down_the_shipped_text(
    tmp_path: Path,
) -> None:
    folder = _folder(tmp_path)
    (folder / "wake-judge.md").write_text(RETITLED_MODEL)

    kept = cf.restore(folder, "wake-judge.md", WAKE, now=NOW)

    assert kept is not None and kept.read_text() == RETITLED_MODEL
    assert (folder / "wake-judge.md").read_text() == WITH_MODEL
    assert cf.load_records(folder)["wake-judge.md"] == Record(digest=cf.digest(WAKE))


def test_restore_drops_an_owner_model_line_that_breaks_the_file(
    tmp_path: Path,
) -> None:
    folder = _folder(tmp_path)
    broken = WAKE.replace("labels: [YES, NO]\n", "labels: [YES, NO]\nmodel: [oops\n")
    (folder / "wake-judge.md").write_text(broken)

    cf.restore(folder, "wake-judge.md", WAKE, now=NOW)

    assert (folder / "wake-judge.md").read_text() == WAKE


def test_restore_of_a_copy_already_shipped_keeps_nothing(tmp_path: Path) -> None:
    folder = _folder(tmp_path)
    (folder / "wake-judge.md").write_text(WAKE)

    assert cf.restore(folder, "wake-judge.md", WAKE, now=NOW) is None
    assert not (folder / "kept").exists()


def test_a_non_utf8_copy_is_kept_byte_for_byte_when_restored(tmp_path: Path) -> None:
    folder = _folder(tmp_path)
    original = WAKE.encode() + b"Caf\xe9\n"
    (folder / "wake-judge.md").write_bytes(original)

    kept = cf.restore(folder, "wake-judge.md", WAKE, now=NOW)

    assert kept is not None and kept.read_bytes() == original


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
    folder = _folder(tmp_path)
    path = folder / "wake-judge.md"
    path.write_text(WAKE)

    with pytest.raises(ValueError, match="version"):
        cf.save_text(folder, "wake-judge.md", RETITLED, version="")
    with pytest.raises(StaleVersion):
        cf.save_text(folder, "wake-judge.md", RETITLED, version="old")
    assert path.read_text() == WAKE

    cf.save_text(folder, "wake-judge.md", RETITLED, version=cf.version_of(WAKE))
    assert path.read_text() == RETITLED
    assert cf.load_records(folder) == {
        "wake-judge.md": Record(digest="", wrote=cf.digest(RETITLED))
    }


def test_a_save_of_an_unedited_shipped_copy_starts_from_its_base(
    tmp_path: Path,
) -> None:
    folder = _folder(tmp_path)
    (folder / "wake-judge.md").write_text(WAKE)

    cf.save_text(
        folder,
        "wake-judge.md",
        RETITLED,
        version=cf.version_of(WAKE),
        shipped=WAKE,
    )

    assert cf.load_records(folder)["wake-judge.md"] == Record(
        digest=cf.digest(WAKE), wrote=cf.digest(RETITLED)
    )


def test_a_save_replaces_a_symlink_rather_than_writing_through(tmp_path: Path) -> None:
    folder = _folder(tmp_path)
    target = tmp_path / "elsewhere.md"
    target.write_text(WAKE)
    link = folder / "wake-judge.md"
    os.symlink(target, link)

    cf.save_text(folder, "wake-judge.md", RETITLED, version=cf.version_of(WAKE))

    assert not link.is_symlink()
    assert link.read_text() == RETITLED
    assert target.read_text() == WAKE


def test_create_text_writes_a_new_file_and_refuses_an_existing_name(
    tmp_path: Path,
) -> None:
    folder = _folder(tmp_path)
    cf.create_text(folder, "memo.md", WAKE)

    assert (folder / "memo.md").read_text() == WAKE
    assert cf.load_records(folder)["memo.md"] == Record(
        digest="", wrote=cf.digest(WAKE)
    )
    with pytest.raises(ValueError, match="exists"):
        cf.create_text(folder, "memo.md", RETITLED)
    assert (folder / "memo.md").read_text() == WAKE


def test_create_text_refuses_a_dangling_link(tmp_path: Path) -> None:
    folder = _folder(tmp_path)
    os.symlink(tmp_path / "nowhere.md", folder / "memo.md")

    with pytest.raises(ValueError, match="exists"):
        cf.create_text(folder, "memo.md", WAKE)
    assert not (tmp_path / "nowhere.md").exists()


def test_remove_keeps_a_copy_unlinks_the_file_and_drops_its_record(
    tmp_path: Path,
) -> None:
    folder = _folder(tmp_path)
    (folder / "memo.md").write_text(WAKE)
    cf.save_records(folder, {"memo.md": Record(digest="", wrote="w")})

    kept = cf.remove(folder, "memo.md", now=NOW)

    assert kept == folder / "kept" / "memo.20261230T200500Z.md"
    assert kept.read_text() == WAKE
    assert not (folder / "memo.md").exists()
    assert cf.load_records(folder) == {}


def test_the_kept_copy_is_invisible_to_the_registry(tmp_path: Path) -> None:
    folder = _folder(tmp_path)
    (folder / "wake-judge.md").write_text(WAKE)
    cf.keep_copy(folder, "wake-judge.md", RETITLED, now=NOW)

    assert [d.name for d in ClassifierRegistry(folder).scan()] == ["wake-judge"]


def test_installed_sources_counts_only_an_installed_packages_file_as_shipped(
    tmp_path: Path,
) -> None:
    code = tmp_path / "code"
    (code / "core-classifiers").mkdir(parents=True)
    (code / "core-classifiers" / "a.md").write_text(WAKE)
    for name in ("p1", "p2"):
        (code / "packages" / name / "classifiers").mkdir(parents=True)
        (code / "packages" / name / "classifiers" / f"{name}.md").write_text(WAKE)
    installed = tmp_path / "installed.yaml"
    installed.write_text("p1: {source: bundled}\n")
    packages = [
        Package("p1", "", code / "packages" / "p1"),
        Package("p2", "", code / "packages" / "p2"),
    ]

    found = cf.installed_sources(code, packages, installed)

    assert found == {
        "a.md": ("chief", code / "core-classifiers" / "a.md"),
        "p1.md": ("p1", code / "packages" / "p1" / "classifiers" / "p1.md"),
    }


def test_shipped_sources_names_each_file_by_its_origin(tmp_path: Path) -> None:
    code = tmp_path / "code"
    (code / "core-classifiers").mkdir(parents=True)
    (code / "core-classifiers" / "a.md").write_text(WAKE)
    (code / "core-classifiers" / "README.md").write_text("docs")
    (code / "packages" / "p1" / "classifiers").mkdir(parents=True)
    (code / "packages" / "p1" / "classifiers" / "b.md").write_text(WAKE)

    found = cf.shipped_sources(code, [code / "packages" / "p1"])

    assert found == {
        "a.md": ("chief", code / "core-classifiers" / "a.md"),
        "b.md": ("p1", code / "packages" / "p1" / "classifiers" / "b.md"),
    }
