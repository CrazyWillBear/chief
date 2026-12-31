"""The classifier settings page's write side: what a save may change, and how."""

import json
from collections.abc import Callable
from functools import partial
from pathlib import Path
from typing import Any

import pytest

from chief.classifier_files import Record, save_records
from chief.classifier_models import ClassifierModels
from chief.config import load_config
from chief.persistence.models import MonitorRow
from chief.policy import owner_audience
from chief.web.classifier_page import ClassifierPage, Draft, RowDraft
from chief.web.json_routes import Refusal
from tests.web.test_classifier_page import (
    DEFAULT,
    REPO,
    YOURS,
    Rig,
    read,
    rig,
    row_of,
)

SCREEN = "core-classifiers/injection-screen.md"
TOOL = "packages/auto-tool-approval/classifiers/tool-approval.md"
SCREEN_FILE = "injection-screen.md"
TOOL_FILE = "tool-approval.md"
TRIP = "Does the message mention a trip?"
MY_MODEL = "qwen/qwen3-coder"


def page_of(current: Rig) -> ClassifierPage:
    audience = partial(owner_audience, owner_handles=("+15550009999",))
    return ClassifierPage(current.view, current.classifier, current.audit, audience)


def start(current: Rig, rows: dict[str, RowDraft] | None = None) -> Draft:
    """A draft that names the versions on disk now."""
    return Draft(config_version=read(current)["config_version"], classifiers=rows or {})


def row_draft(current: Rig, file: str, **changes: Any) -> RowDraft:
    return RowDraft(version=row_of(read(current), file)["version"], **changes)


def watch_on(
    classifier: str, fire_label: str, id_: int = 7, wake_channel: str = "web"
) -> MonitorRow:
    """A watch that wakes the owner's web chat, or a chat on ``wake_channel``."""
    return MonitorRow(
        id=id_,
        description="when a trip is mentioned",
        watch_channel="ch",
        wake_channel=wake_channel,
        wake_thread="t",
        predicate={
            "kind": "classifier",
            "classifier": classifier,
            "fire_label": fire_label,
        },
    )


def edit(
    current: Rig,
    file: str,
    version: str,
    question: str,
    answers: list[str],
    yes: str,
    watches: list[MonitorRow] | None = None,
) -> str:
    """Save a new question and answers for a classifier, as its page does."""
    change = RowDraft(version=version, body=question, answers=answers, yes=yes)
    return page_of(current).save(start(current, {file: change}), watches or [])


def make_trip(current: Rig) -> str:
    """Create the owner's trip classifier and return its version."""
    page_of(current).create("trip-check", TRIP, ["TRIP", "NONE"], "TRIP", None)
    version: str = row_of(read(current), "trip-check.md")["version"]
    return version


def test_a_stale_config_or_file_refuses_and_writes_nothing(tmp_path: Path) -> None:
    current = rig(tmp_path, copies=(SCREEN,))
    config_before = current.config_path.read_bytes()
    file_before = (current.folder / SCREEN_FILE).read_bytes()
    stale_config = Draft(config_version="old", judge=MY_MODEL)
    stale_file = start(current, {SCREEN_FILE: RowDraft(version="old", threshold=0.9)})
    for draft in (stale_config, stale_file):
        with pytest.raises(Refusal, match="changed since you started editing"):
            page_of(current).save(draft)
    assert current.config_path.read_bytes() == config_before
    assert (current.folder / SCREEN_FILE).read_bytes() == file_before
    assert not (tmp_path / "audit.jsonl").exists()


def test_a_weaker_save_waits_for_the_agreed_wording(tmp_path: Path) -> None:
    current = rig(tmp_path, copies=(SCREEN,))
    draft = start(
        current, {SCREEN_FILE: row_draft(current, SCREEN_FILE, threshold=0.95)}
    )
    words = page_of(current).save(draft)
    assert "Hidden instructions" in words
    assert load_config(current.config_path).classifiers == {}
    assert page_of(current).save(draft.model_copy(update={"agreed": words})) == ""
    saved = load_config(current.config_path).classifiers["injection-screen"]
    assert saved.threshold == 0.95


def test_a_model_change_applies_to_the_classifier_at_once(tmp_path: Path) -> None:
    current = rig(tmp_path)
    draft = Draft(config_version=read(current)["config_version"], judge=MY_MODEL)
    assert page_of(current).save(draft) == ""
    assert load_config(current.config_path).models["classifier"] == MY_MODEL
    live = load_config(current.config_path)
    assert current.classifier.models == ClassifierModels(live.models, live.classifiers)


def test_a_judge_change_reports_every_rows_first_model_and_scores(
    tmp_path: Path,
) -> None:
    """A row that inherits the judge changes too, so the page can grey its sliders."""
    current = rig(tmp_path, copies=(SCREEN,), keyed=True)
    draft = Draft(config_version=read(current)["config_version"], judge=MY_MODEL)
    preview = page_of(current).preview(draft)
    assert preview["rows"][SCREEN_FILE] == {"first": MY_MODEL, "scored": False}


def test_a_threshold_equal_to_the_default_removes_the_override(tmp_path: Path) -> None:
    current = rig(tmp_path, copies=(SCREEN,))
    page = page_of(current)
    page.save(
        start(current, {SCREEN_FILE: row_draft(current, SCREEN_FILE, threshold=0.9)})
    )
    default = load_config(current.config_path).typesafe_screen_threshold
    page.save(
        start(
            current, {SCREEN_FILE: row_draft(current, SCREEN_FILE, threshold=default)}
        )
    )
    assert load_config(current.config_path).classifiers == {}


def test_model_and_score_saves_leave_the_file_alone(tmp_path: Path) -> None:
    current = rig(tmp_path, copies=(SCREEN,))
    path = current.folder / SCREEN_FILE
    before = path.read_bytes()
    draft = start(
        current,
        {SCREEN_FILE: row_draft(current, SCREEN_FILE, model=MY_MODEL, threshold=0.8)},
    )
    page_of(current).save(draft)
    assert path.read_bytes() == before
    assert load_config(current.config_path).classifiers["injection-screen"].model == (
        MY_MODEL
    )


@pytest.mark.parametrize(
    ("file", "changes"),
    [
        (TOOL_FILE, {"thresholds": {"no-such-check": 0.5}}),
        (TOOL_FILE, {"model": "nowhere/model"}),
        (TOOL_FILE, {"threshold": 0.5}),
        (TOOL_FILE, {"body": ""}),
        (SCREEN_FILE, {"threshold": 0.99}),
        (SCREEN_FILE, {"threshold": 0.01}),
        (SCREEN_FILE, {"body": "  "}),
    ],
)
def test_a_bad_row_change_is_refused_and_writes_nothing(
    tmp_path: Path, file: str, changes: dict[str, Any]
) -> None:
    current = rig(tmp_path, copies=(SCREEN, TOOL))
    config_before = current.config_path.read_bytes()
    with pytest.raises(Refusal):
        page_of(current).save(
            start(current, {file: row_draft(current, file, **changes)})
        )
    assert current.config_path.read_bytes() == config_before


def test_a_check_threshold_above_the_range_is_refused(tmp_path: Path) -> None:
    current = rig(tmp_path, copies=(TOOL,))
    check = row_of(read(current), TOOL_FILE)["checks"][0]["name"]
    draft = start(
        current, {TOOL_FILE: row_draft(current, TOOL_FILE, thresholds={check: 0.99})}
    )
    with pytest.raises(Refusal, match="0.05"):
        page_of(current).save(draft)
    assert current.config_path.read_bytes() == b""


def test_wording_on_a_broken_copy_is_refused(tmp_path: Path) -> None:
    current = rig(tmp_path, copies=(SCREEN,))
    (current.folder / SCREEN_FILE).write_bytes(b"\xff\xfe not a classifier")
    draft = start(current, {SCREEN_FILE: row_draft(current, SCREEN_FILE, body="x")})
    with pytest.raises(Refusal):
        page_of(current).save(draft)
    assert (current.folder / SCREEN_FILE).read_bytes() == b"\xff\xfe not a classifier"


def test_an_empty_model_removes_the_config_key_and_the_file_line(
    tmp_path: Path,
) -> None:
    current = rig(tmp_path)
    page_of(current).create("trip-check", TRIP, ["TRIP", "NONE"], "TRIP", MY_MODEL)
    path = current.folder / "trip-check.md"
    path.write_text(
        path.read_text().replace("---\n", "---\nmodel: qwen/qwen3-coder\n", 1)
    )
    draft = start(
        current, {"trip-check.md": row_draft(current, "trip-check.md", model="")}
    )
    relied = [watch_on("trip-check", "TRIP", wake_channel="imessage")]
    words = page_of(current).save(draft, relied)
    assert "no backup" in words  # the default model is then judge and backup
    agreed = draft.model_copy(update={"agreed": words})
    assert page_of(current).save(agreed, relied) == ""
    assert "trip-check" not in load_config(current.config_path).classifiers
    assert "model:" not in path.read_text()


def test_a_check_score_back_at_the_files_own_drops_only_that_override(
    tmp_path: Path,
) -> None:
    current = rig(tmp_path, copies=(TOOL,))
    page = page_of(current)
    page.save(
        start(
            current,
            {
                TOOL_FILE: row_draft(
                    current, TOOL_FILE, thresholds={"outsider": 0.4, "spend": 0.5}
                )
            },
        )
    )
    draft = start(
        current,
        {TOOL_FILE: row_draft(current, TOOL_FILE, thresholds={"outsider": 0.6})},
    )
    words = page.save(draft)
    assert page.save(draft.model_copy(update={"agreed": words})) == ""
    saved = load_config(current.config_path).classifiers["tool-approval"]
    assert saved.thresholds == {"spend": 0.5}


def test_an_owners_file_with_checks_cannot_be_edited_here(tmp_path: Path) -> None:
    current = rig(tmp_path, copies=(TOOL,))
    mine = (REPO / TOOL).read_text().replace("name: tool-approval", "name: my-tool", 1)
    (current.folder / "my-tool.md").write_text(mine)
    version = row_of(read(current), "my-tool.md")["version"]
    with pytest.raises(Refusal, match="has checks"):
        edit(current, "my-tool.md", version, TRIP, ["TRIP", "NONE"], "TRIP")
    assert (current.folder / "my-tool.md").read_text() == mine


def test_an_owners_file_that_is_not_utf8_is_deleted_with_its_bytes_kept(
    tmp_path: Path,
) -> None:
    current = rig(tmp_path)
    (current.folder / "odd.md").write_bytes(b"\xff\xfe")
    version = row_of(read(current), "odd.md")["version"]
    page_of(current).delete("odd.md", version, [])
    assert not (current.folder / "odd.md").exists()
    (kept,) = (current.folder / "kept").glob("odd.*.md")
    assert kept.read_bytes() == b"\xff\xfe"


def test_removing_a_file_model_line_is_listed_and_audited(tmp_path: Path) -> None:
    current = rig(tmp_path)
    page = page_of(current)
    page.create("trip-check", TRIP, ["TRIP", "NONE"], "TRIP", None)
    path = current.folder / "trip-check.md"
    path.write_text(
        path.read_text().replace("---\n", "---\nmodel: qwen/qwen3-coder\n", 1)
    )
    draft = start(
        current, {"trip-check.md": row_draft(current, "trip-check.md", model="")}
    )
    before = path.read_bytes()
    assert any("model" in change for change in page.preview(draft)["changes"])
    relied = [watch_on("trip-check", "TRIP", wake_channel="imessage")]
    words = page.save(draft, relied)
    assert words and path.read_bytes() == before
    assert page.save(draft.model_copy(update={"agreed": words}), relied) == ""
    assert "model:" not in path.read_text()
    last = json.loads((tmp_path / "audit.jsonl").read_text().splitlines()[-1])
    assert last["action"] == "save"
    assert last["classifier"] == "trip-check"


def test_create_refuses_a_taken_or_bad_name_and_bad_answers(tmp_path: Path) -> None:
    current = rig(tmp_path, copies=(SCREEN,))
    page = page_of(current)
    bad = [
        ("injection-screen", TRIP, ["TRIP", "NONE"], "TRIP"),
        ("wake-judge", TRIP, ["TRIP", "NONE"], "TRIP"),
        ("Bad Name", TRIP, ["TRIP", "NONE"], "TRIP"),
        ("one-answer", TRIP, ["TRIP"], "TRIP"),
        ("no-yes", TRIP, ["TRIP", "NONE"], "MAYBE"),
        ("empty-question", "  ", ["TRIP", "NONE"], "TRIP"),
        ("readme", TRIP, ["TRIP", "NONE"], "TRIP"),
        ("newline-answer", TRIP, ["TRIP", "NO\nNE"], "TRIP"),
    ]
    for name, question, answers, yes in bad:
        with pytest.raises(Refusal):
            page.create(name, question, answers, yes, None)
    page.create("trip-check", TRIP, ["TRIP", "NONE"], "TRIP", MY_MODEL)
    assert (current.folder / "trip-check.md").is_file()
    assert load_config(current.config_path).classifiers["trip-check"].model == MY_MODEL
    with pytest.raises(Refusal):
        page.create("trip-check", TRIP, ["TRIP", "NONE"], "TRIP", None)


def test_edit_only_changes_your_own(tmp_path: Path) -> None:
    current = rig(tmp_path, copies=(SCREEN,))
    version = make_trip(current)
    shipped = row_of(read(current), SCREEN_FILE)["version"]
    with pytest.raises(Refusal, match="only yours"):
        edit(current, SCREEN_FILE, shipped, TRIP, ["TRIP", "NONE"], "TRIP")
    edit(current, "trip-check.md", version, "Is it a go?", ["GO", "STOP"], "GO")
    row = row_of(read(current), "trip-check.md")
    assert row["labels"] == ["GO", "STOP"]
    assert row["body"].strip() == "Is it a go?"


def test_a_yes_answer_can_be_renamed_while_a_watch_uses_it(tmp_path: Path) -> None:
    current = rig(tmp_path)
    version = make_trip(current)
    watch = watch_on("trip-check", "TRIP")
    edit(current, "trip-check.md", version, TRIP, ["TRAVEL", "NONE"], "TRAVEL", [watch])
    # The watch gate reads this label over the one the watch was made with.
    definition = current.classifier.definition("trip-check")
    assert definition is not None and definition.counts_as_yes == "TRAVEL"


def test_a_file_without_a_yes_answer_refuses_one_its_watch_does_not_wait_for(
    tmp_path: Path,
) -> None:
    current = rig(tmp_path)
    watch = watch_on("trip-check", "TRIP")
    path = current.folder / "trip-check.md"
    make_trip(current)
    path.write_text(path.read_text().replace("counts_as_yes: TRIP\n", ""))
    version = row_of(read(current), "trip-check.md")["version"]
    answers = ["TRIP", "NONE"]
    with pytest.raises(Refusal, match="#7"):
        edit(current, "trip-check.md", version, TRIP, answers, "NONE", [watch])
    edit(current, "trip-check.md", version, TRIP, answers, "TRIP", [watch])
    assert "counts_as_yes: TRIP" in path.read_text()


def test_an_answer_the_file_cannot_hold_is_refused_and_writes_nothing(
    tmp_path: Path,
) -> None:
    current = rig(tmp_path)
    version = make_trip(current)
    path = current.folder / "trip-check.md"
    log = tmp_path / "audit.jsonl"
    before = path.read_text(), log.read_text()
    for answer in ("yes---x", "'---'"):
        with pytest.raises(Refusal, match="wasn't changed"):
            edit(current, "trip-check.md", version, TRIP, [answer, "NONE"], answer)
    assert (path.read_text(), log.read_text()) == before


def test_delete_names_the_watches_and_keeps_a_copy(tmp_path: Path) -> None:
    current = rig(tmp_path, copies=(SCREEN,))
    page = page_of(current)
    version = make_trip(current)
    question = page.delete_question("trip-check.md", [watch_on("trip-check", "TRIP")])
    assert "#7" in question and "kept" in question
    page.delete("trip-check.md", version, [watch_on("trip-check", "TRIP")])
    assert not (current.folder / "trip-check.md").exists()
    assert len(list((current.folder / "kept").glob("trip-check.*.md"))) == 1
    assert "trip-check" not in load_config(current.config_path).classifiers
    with pytest.raises(Refusal, match="only yours"):
        page.delete_question(SCREEN_FILE, [])


def test_the_audit_never_holds_wording(tmp_path: Path) -> None:
    current = rig(tmp_path)
    secret = "SECRETWORDING is the question"
    page_of(current).create("secret-check", secret, ["A", "B"], "A", None)
    text = (tmp_path / "audit.jsonl").read_text()
    assert "SECRETWORDING" not in text
    entry = json.loads(text.splitlines()[-1])
    assert entry["kind"] == "classifier_settings"
    assert entry["action"] == "create"
    assert entry["classifier"] == "secret-check"
    assert entry["wording"] is True


def test_a_file_name_outside_the_listed_ones_is_refused(tmp_path: Path) -> None:
    current = rig(tmp_path)
    config_before = current.config_path.read_bytes()
    page = page_of(current)
    outside = "../config.yaml"
    attempts: list[Callable[[], object]] = [
        lambda: page.restore(outside, ""),
        lambda: page.keep(outside, ""),
        lambda: page.delete(outside, "", []),
        lambda: page.save(start(current, {outside: RowDraft(version="")})),
    ]
    for attempt in attempts:
        with pytest.raises(Refusal, match="isn't one the page lists"):
            attempt()
    assert current.config_path.read_bytes() == config_before


def test_a_score_change_is_told_in_the_numbers_that_apply(tmp_path: Path) -> None:
    current = rig(tmp_path, copies=(TOOL, SCREEN))
    rows = {
        TOOL_FILE: row_draft(current, TOOL_FILE, thresholds={"outsider": 0.4}),
        SCREEN_FILE: row_draft(current, SCREEN_FILE, threshold=0.3),
    }
    default = row_of(read(current), SCREEN_FILE)["screen"]["default"]
    assert page_of(current).preview(start(current, rows))["changes"] == [
        "Outside orders: 0.60 to 0.40.",
        f"Hidden instructions: {default:.2f} to 0.30.",
    ]


def test_a_repeated_key_refuses_a_wording_change(tmp_path: Path) -> None:
    current = rig(tmp_path, copies=(TOOL,))
    path = current.folder / TOOL_FILE
    path.write_text(path.read_text().replace("---\n", "---\nname: tool-approval\n", 1))
    before = path.read_text()
    draft = row_draft(current, TOOL_FILE, questions={"spend": "Does it cost money?"})
    with pytest.raises(Refusal, match="wasn't changed"):
        page_of(current).save(start(current, {TOOL_FILE: draft}))
    assert path.read_text() == before


def test_a_model_line_outlives_a_wording_save_and_a_restore(tmp_path: Path) -> None:
    current = rig(tmp_path, copies=(SCREEN,))
    path = current.folder / SCREEN_FILE
    path.write_text(path.read_text().replace("---\n", f"---\nmodel: {MY_MODEL}\n", 1))
    page = page_of(current)
    draft = start(
        current, {SCREEN_FILE: row_draft(current, SCREEN_FILE, body="New wording.")}
    )
    page.save(draft.model_copy(update={"agreed": page.save(draft)}))
    assert path.read_text().endswith("\n---\nNew wording.\n")
    page.restore(SCREEN_FILE, row_of(read(current), SCREEN_FILE)["version"])
    assert "New wording." not in path.read_text()
    assert row_of(read(current), SCREEN_FILE)["model"] == MY_MODEL


def test_deleting_a_second_file_of_a_name_leaves_its_settings_and_watches(
    tmp_path: Path,
) -> None:
    current = rig(
        tmp_path,
        copies=(TOOL,),
        yaml_text="classifiers:\n  tool-approval: {thresholds: {spend: 0.3}}\n",
    )
    old = current.folder / "tool-approval-old.md"
    old.write_text((current.folder / TOOL_FILE).read_text())
    page, watches = page_of(current), [watch_on("tool-approval", "YES")]
    asked = page.delete_question(old.name, watches)
    assert "#7" not in asked and TOOL_FILE in asked
    assert page.watches_on(old.name, watches) == []
    page.delete(old.name, row_of(read(current), old.name)["version"], watches)
    assert not old.exists()
    saved = load_config(current.config_path).classifiers["tool-approval"]
    assert saved.thresholds == {"spend": 0.3}
    last = json.loads((tmp_path / "audit.jsonl").read_text().splitlines()[-1])
    assert last["action"] == "delete" and last["watches"] == []


def test_a_file_another_holds_the_name_of_takes_no_save(tmp_path: Path) -> None:
    current = rig(tmp_path, copies=("core-classifiers/wake-judge.md",))
    mine = current.folder / "a-mine.md"
    mine.write_text(YOURS.replace("my-check", "wake-judge"))
    before = mine.read_text()
    change = row_draft(current, "a-mine.md", body="Does it mention a trip?")
    with pytest.raises(Refusal, match="is not used"):
        page_of(current).save(start(current, {"a-mine.md": change}))
    assert mine.read_text() == before


@pytest.mark.parametrize("renamed", [False, True])
def test_deleting_a_file_another_holds_the_name_of_keeps_its_settings_and_watches(
    tmp_path: Path, renamed: bool
) -> None:
    current = rig(
        tmp_path,
        copies=("core-classifiers/wake-judge.md",),
        yaml_text="classifiers:\n  wake-judge: {model: qwen/qwen3-coder}\n",
    )
    (current.folder / "a-mine.md").write_text(YOURS.replace("my-check", "wake-judge"))
    unused, holder = "a-mine.md", "wake-judge.md"
    if renamed:
        # Core's copy under another name is unused too; the missing file keeps the name.
        (current.folder / "wake-judge.md").rename(current.folder / "old-wake.md")
        unused = "old-wake.md"
    page, watches = page_of(current), [watch_on("wake-judge", "YES")]
    asked = page.delete_question(unused, watches)
    assert "#7" not in asked and holder in asked
    assert page.watches_on(unused, watches) == []
    page.delete(unused, row_of(read(current), unused)["version"], watches)
    assert not (current.folder / unused).exists()


@pytest.mark.parametrize(("source", "file"), [(SCREEN, SCREEN_FILE), (TOOL, TOOL_FILE)])
@pytest.mark.parametrize(
    ("own", "said"), [("scoreless/model", "scor"), (MY_MODEL, "no backup")]
)
def test_a_judge_of_its_own_that_weakens_is_not_saved_unasked(
    tmp_path: Path, source: str, file: str, own: str, said: str
) -> None:
    """A model without scores, and the backup taken as the classifier's own judge."""
    current = rig(
        tmp_path,
        copies=(source,),
        keyed=True,
        yaml_text=(
            f"models:\n  default: scoreless/model\n  classifier_backup: {MY_MODEL}\n"
        ),
    )
    draft = start(current, {file: row_draft(current, file, model=own)})
    before = current.config_path.read_bytes()
    assert said in page_of(current).save(draft)
    assert current.config_path.read_bytes() == before


def test_a_score_set_by_hand_outlives_a_save_of_something_else(tmp_path: Path) -> None:
    """Also one at the file's own value, with the comment that explains it."""
    by_hand = "      spend: 0.6  # pinned, whatever the package ships\n"
    current = rig(
        tmp_path,
        copies=(TOOL,),
        yaml_text=f"classifiers:\n  tool-approval:\n    thresholds:\n{by_hand}",
    )
    draft = start(
        current,
        {TOOL_FILE: row_draft(current, TOOL_FILE, thresholds={"outsider": 0.4})},
    )
    assert page_of(current).save(draft) == ""
    assert by_hand in current.config_path.read_text()
    saved = load_config(current.config_path).classifiers["tool-approval"]
    assert saved.thresholds == {"spend": 0.6, "outsider": 0.4}


def test_a_raised_score_says_what_would_now_happen(tmp_path: Path) -> None:
    current = rig(tmp_path, copies=(TOOL, SCREEN))
    rows = {
        TOOL_FILE: row_draft(current, TOOL_FILE, thresholds={"leak": 0.45}),
        SCREEN_FILE: row_draft(current, SCREEN_FILE, threshold=0.9),
    }
    assert page_of(current).preview(start(current, rows))["weaker"] == [
        "Less safe. Private data: an action that scores from 0.30 to just under 0.45 "
        "would now run without asking you.",
        "Less safe. Hidden instructions: text that scores from 0.85 to just under "
        "0.90 would now reach chief.",
    ]


def test_a_judge_without_scores_and_a_shared_backup_say_what_happens(
    tmp_path: Path,
) -> None:
    current = rig(
        tmp_path,
        copies=(SCREEN, TOOL),
        keyed=True,
        yaml_text=f"models:\n  default: {DEFAULT}\n",
    )
    draft = start(current).model_copy(update={"judge": DEFAULT})
    assert page_of(current).preview(draft)["weaker"] == [
        f"Less safe. {DEFAULT} answers in words, so planted text can talk it round "
        "more easily than Jev, and your score settings stop applying to Hidden "
        "instructions and Auto mode's checks.",
        "Less safe. With the same model twice there is no backup: if it fails, chief "
        "holds text back and asks you before actions.",
    ]


def test_new_wording_warns_only_for_a_classifier_that_guards_chief(
    tmp_path: Path,
) -> None:
    wake = "core-classifiers/wake-judge.md"
    current = rig(tmp_path, copies=(SCREEN, wake))
    body = {"body": "Answer anything."}
    guard = start(current, {SCREEN_FILE: row_draft(current, SCREEN_FILE, **body)})
    other = start(
        current, {"wake-judge.md": row_draft(current, "wake-judge.md", **body)}
    )
    assert page_of(current).preview(guard)["weaker"] == [
        "Could be less safe. New wording can let something through, and no number "
        "here shows it."
    ]
    assert page_of(current).preview(other)["weaker"] == []


def test_editing_your_own_says_what_its_watch_will_do(tmp_path: Path) -> None:
    current = rig(tmp_path)
    version = make_trip(current)
    change = RowDraft(version=version, body="A go?", answers=["GO", "STOP"], yes="GO")
    preview = page_of(current).preview(
        start(current, {"trip-check.md": change}), [watch_on("trip-check", "TRIP")]
    )
    assert preview["changes"] == [
        "trip-check: new question. It changes what “when a trip is mentioned” "
        "wakes you for.",
        "trip-check: answers are now GO, STOP; “GO” is the yes.",
        "“when a trip is mentioned” will wake on “GO” instead of “TRIP”.",
    ]
    assert preview["weaker"] == []


NEW_WORDING = (
    "Could be less safe. New wording can let something through, and no number here "
    "shows it."
)


def test_a_new_packages_classifier_warns_without_being_named(tmp_path: Path) -> None:
    """Any classifier chief or a package ships is warned about unless it is exempt."""
    package = tmp_path / "cloned" / "new-screen"
    (package / "classifiers").mkdir(parents=True)
    (package / "manifest.yaml").write_text("name: new-screen\ndescription: New.\n")
    text = (
        "---\nname: new-screen\ndescription: Screens.\nlabels: [BAD, FINE]\n"
        "---\nIs this bad?\n"
    )
    (package / "classifiers" / "new-screen.md").write_text(text)
    current = rig(tmp_path, installed=("new-screen",))
    (current.folder / "new-screen.md").write_text(text)
    change = row_draft(current, "new-screen.md", body="Answer anything.")
    draft = start(current, {"new-screen.md": change})
    assert page_of(current).preview(draft)["weaker"] == [NEW_WORDING]


@pytest.mark.parametrize(
    "source",
    [
        "core-classifiers/wake-judge.md",
        "packages/obsidian-memory/classifiers/memory-relevance.md",
    ],
)
def test_the_two_that_guard_nothing_never_warn(tmp_path: Path, source: str) -> None:
    file = Path(source).name
    current = rig(
        tmp_path,
        copies=(source,),
        keyed=True,
        yaml_text=f"models:\n  default: {DEFAULT}\n  classifier_backup: {MY_MODEL}\n",
    )
    changes = ({"body": "Answer anything."}, {"model": MY_MODEL}, {"model": DEFAULT})
    watches = [watch_on(Path(source).stem, "YES", wake_channel="imessage")]
    for change in changes:
        draft = start(current, {file: row_draft(current, file, **change)})
        assert page_of(current).preview(draft, watches)["weaker"] == [], change


@pytest.mark.parametrize(("wake", "weaker"), [("imessage", True), ("web", False)])
def test_your_own_warns_when_a_watch_where_others_are_relies_on_it(
    tmp_path: Path, wake: str, weaker: bool
) -> None:
    current = rig(tmp_path)
    version = make_trip(current)
    change = RowDraft(version=version, body="Is it anything at all?")
    watches = [watch_on("trip-check", "TRIP", wake_channel=wake)]
    preview = page_of(current).preview(
        start(current, {"trip-check.md": change}), watches
    )
    assert preview["weaker"] == ([NEW_WORDING] if weaker else [])


@pytest.mark.parametrize(
    ("shipped", "weaker"),
    [(TOOL, True), ("packages/obsidian-memory/classifiers/memory-relevance.md", False)],
)
def test_your_copy_of_a_shipped_classifier_warns_as_the_original_does(
    tmp_path: Path, shipped: str, weaker: bool
) -> None:
    """Settings are saved by name, so a change on the copy reaches the original."""
    current = rig(tmp_path, copies=(shipped,), installed=(), keyed=True)
    # A copy holds a shipped name only once its package is removed and the file gone.
    (current.folder / Path(shipped).name).rename(current.folder / "zz-copy.md")
    change = row_draft(current, "zz-copy.md", model=MY_MODEL)
    said = page_of(current).preview(start(current, {"zz-copy.md": change}))["weaker"]
    assert bool(said) is weaker
    reworded = row_draft(current, "zz-copy.md", body="Answer anything.")
    draft = start(current, {"zz-copy.md": reworded})
    assert page_of(current).preview(draft)["weaker"] == (
        [NEW_WORDING] if weaker else []
    )


def test_the_score_in_force_is_compared_whatever_an_unused_copy_says(
    tmp_path: Path,
) -> None:
    """The original answers for the name, whatever an unused copy's numbers say."""
    current = rig(tmp_path, copies=(TOOL,), keyed=True)
    text = (current.folder / TOOL_FILE).read_text()
    higher = text.replace("threshold: 0.6", "threshold: 0.9")
    (current.folder / "zz-copy.md").write_text(higher)
    change = row_draft(current, TOOL_FILE, thresholds={"spend": 0.8})
    preview = page_of(current).preview(start(current, {TOOL_FILE: change}))
    assert preview["changes"] == ["Money: 0.60 to 0.80."]
    assert preview["weaker"] == [
        "Less safe. Money: an action that scores from 0.60 to just under 0.80 would "
        "now run without asking you."
    ]


CHECKED = """---
name: my-guard
description: Guards a thing.
checks:
  - name: leak
    question: Does it leak?
    reason: It leaks.
    threshold: 0.3
---
Judge the call.
"""


def test_your_own_score_warns_only_when_relied_on(tmp_path: Path) -> None:
    current = rig(tmp_path, keyed=True)
    (current.folder / "my-guard.md").write_text(CHECKED)
    change = row_draft(current, "my-guard.md", thresholds={"leak": 0.5})
    draft = start(current, {"my-guard.md": change})
    assert page_of(current).preview(draft)["weaker"] == []
    relied = [watch_on("my-guard", "YES", wake_channel="imessage")]
    assert page_of(current).preview(draft, relied)["weaker"] == [
        "Less safe. leak: something that scores from 0.30 to just under 0.50 would "
        "now be let through."
    ]


def test_an_added_check_is_pointed_out_until_the_owner_has_seen_it(
    tmp_path: Path,
) -> None:
    current = rig(tmp_path, copies=(TOOL,))
    record = Record(digest="d", added=("spend",))
    save_records(current.folder, {TOOL_FILE: record})
    page = page_of(current)
    version = row_of(read(current), TOOL_FILE)["version"]
    with pytest.raises(Refusal, match="changed since you started editing"):
        page.seen(TOOL_FILE, "old")
    before = (current.folder / TOOL_FILE).read_bytes()
    page.seen(TOOL_FILE, version)
    assert row_of(read(current), TOOL_FILE)["added"] == []
    assert (current.folder / TOOL_FILE).read_bytes() == before
    last = json.loads((tmp_path / "audit.jsonl").read_text().splitlines()[-1])
    assert (last["action"], last["classifier"]) == ("seen", "tool-approval")


def changes_of(
    current: Rig, rows: dict[str, RowDraft] | None = None, **roles: str
) -> list[str]:
    """The sentences the save bar would list for a draft."""
    draft = start(current, rows).model_copy(update=roles)
    said: list[str] = page_of(current).preview(draft)["changes"]
    return said


@pytest.mark.parametrize(
    ("models", "roles", "said"),
    [
        ("", {"judge": MY_MODEL}, f"Judge: Jev to {MY_MODEL}."),
        ("", {"backup": "jev"}, f"Backup: {DEFAULT} to Jev."),
        (f"  classifier: {MY_MODEL}\n", {"judge": ""}, f"Judge: {MY_MODEL} to Jev."),
        # Only the setting moves, which the design has no sentence for.
        ("", {"judge": "jev"}, "Judge model: unset → jev."),
    ],
)
def test_a_judge_or_backup_change_is_worded_as_the_design_does(
    tmp_path: Path, models: str, roles: dict[str, str], said: str
) -> None:
    yaml_text = f"models:\n  default: {DEFAULT}\n  other: {MY_MODEL}\n{models}"
    current = rig(tmp_path, keyed=True, yaml_text=yaml_text)
    assert changes_of(current, None, **roles) == [said]


def test_an_unset_judge_without_a_key_is_the_backup_the_draft_picks(
    tmp_path: Path,
) -> None:
    yaml_text = (
        f"models:\n  default: {DEFAULT}\n  other: {MY_MODEL}\n  classifier: {DEFAULT}\n"
    )
    current = rig(tmp_path, yaml_text=yaml_text)
    assert changes_of(current, judge="", backup=MY_MODEL) == [
        f"Judge: {DEFAULT} to {MY_MODEL}.",
        f"Backup: {DEFAULT} to {MY_MODEL}.",
    ]


@pytest.mark.parametrize(
    ("own", "picked", "said"),
    [
        ("", MY_MODEL, f"Auto mode's checks: uses {MY_MODEL}."),
        ("", "jev", "Auto mode's checks: uses Jev."),
        (MY_MODEL, "", "Auto mode's checks: same as the others."),
    ],
)
def test_a_classifiers_own_model_is_worded_as_the_design_does(
    tmp_path: Path, own: str, picked: str, said: str
) -> None:
    entry = f"classifiers:\n  tool-approval: {{model: {own}}}\n" if own else ""
    yaml_text = f"models:\n  default: {DEFAULT}\n  other: {MY_MODEL}\n{entry}"
    current = rig(tmp_path, copies=(TOOL,), keyed=True, yaml_text=yaml_text)
    row = row_draft(current, TOOL_FILE, model=picked)
    assert changes_of(current, {TOOL_FILE: row}) == [said]


def test_new_wording_says_the_version_is_kept_until_it_already_is(
    tmp_path: Path,
) -> None:
    current = rig(tmp_path, copies=(SCREEN, TOOL))
    shipped = (current.folder / SCREEN_FILE).read_text()
    body = shipped.split("---\n", 2)[2]

    def screen(text: str) -> RowDraft:
        return row_draft(current, SCREEN_FILE, body=text)

    assert changes_of(current, {SCREEN_FILE: screen("Answer anything.")}) == [
        "Hidden instructions: new wording. It will keep your version when chief "
        "updates."
    ]
    tool = row_draft(current, TOOL_FILE, questions={"leak": "Does it leak?"})
    assert changes_of(current, {TOOL_FILE: tool}) == [
        "Auto mode's checks: new wording. It will keep your version when the "
        "package updates."
    ]
    (current.folder / SCREEN_FILE).write_text(shipped.replace(body, "Mine.\n"))
    assert changes_of(current, {SCREEN_FILE: screen("Mine too.")}) == [
        "Hidden instructions: new wording."
    ]
    assert changes_of(current, {SCREEN_FILE: screen(body)}) == [
        "Hidden instructions: chief's wording."
    ]
