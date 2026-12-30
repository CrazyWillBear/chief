"""The report over auto mode's decision records."""

import importlib
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest

from chief.audit import AUDIT_NAME, AuditLog
from chief.classifier_checks import Check, Checked
from chief.decision_records import DECISIONS_DIR, DecisionRecords
from chief.home import chief_home
from chief.provider.base import ToolCall
from chief.tools import ToolContext

PACKAGE = Path(__file__).resolve().parents[2] / "packages" / "auto-tool-approval"
LEAK = Check("leak", "Does it leak?", 0.3, "leaks data")
ASK = "hook:auto-tool-approval:ask+card:"


@pytest.fixture
def script(monkeypatch: pytest.MonkeyPatch) -> ModuleType:
    monkeypatch.syspath_prepend(str(PACKAGE))
    monkeypatch.delenv("CHIEF_SANDBOXED", raising=False)
    return importlib.import_module("report_decisions")


def records() -> DecisionRecords:
    return DecisionRecords(chief_home() / DECISIONS_DIR)


def judged(path: str, score: float | None, subagent: str | None = None) -> str:
    """Record one judged call; its id. A None score is a failed judge."""
    before = set(records().read()[0])
    checked = None
    if score is not None:
        tripped = (LEAK,) if score >= LEAK.threshold else ()
        checked = Checked((LEAK,), tripped, {"leak": score})
    call = ToolCall(id="1", name="write_file", arguments={"path": path})
    context = ToolContext("web:x", "web", subagent)
    records().add(call, context, f"private words about {path}", checked)
    [name] = set(records().read()[0]) - before
    return name


def answered(path: str, outcome: str, **extra: Any) -> None:
    AuditLog(chief_home() / "data" / AUDIT_NAME).record(
        "tool_call",
        tool="write_file",
        arguments={"path": path},
        outcome=outcome,
        thread="web:x",
        channel="web",
        **extra,
    )


def section(out: str, title: str) -> str:
    return out.split(f"\n\n{title}\n", 1)[1].split("\n\n", 1)[0]


def test_the_report_counts_cards_answers_failures_and_near_misses(
    script: ModuleType, capsys: pytest.CaptureFixture[str]
) -> None:
    approved = judged("/a", 0.9)
    answered("/a", ASK + "pending")
    answered("/a", ASK + "once")
    # Records from before the gate wrote "here" and "everywhere" say "always".
    always = judged("/b", 0.3, subagent="sub-1")
    answered("/b", "network:" + ASK + "always", subagent="sub-1")
    here = judged("/i", 0.3)
    answered("/i", ASK + "here")
    everywhere = judged("/h", 0.9)
    answered("/h", ASK + "everywhere")
    refused = judged("/c", 0.5)
    answered("/c", ASK + "deny")
    unanswered = judged("/d", 0.5)
    answered("/d", ASK + "expired")
    failed = judged("/e", None)
    near = judged("/f", 0.2)
    far = judged("/g", 0.1)
    answered("/g", "hook:auto-tool-approval:allow")

    assert script.main([]) == 0

    out = capsys.readouterr().out
    for line in (
        "calls judged: 9",
        "cards raised: 7",
        "  approved (likely needless): 4",
        "  refused: 1",
        "  no answer: 2",
        "failures: 1",
        "ran close to a threshold: 1",
    ):
        assert f"\n{line}\n" in out
    title = "approved (likely needless)"
    assert approved in section(out, title) and always in section(out, title)
    assert here in section(out, title) and everywhere in section(out, title)
    assert refused in section(out, "refused")
    assert unanswered in section(out, "no answer")
    assert failed in section(out, "no answer")
    assert failed in section(out, "failures")
    assert near in section(out, "ran close to a threshold")
    assert "leak 0.20 (trips at 0.3)" in section(out, "ran close to a threshold")
    assert far not in out
    assert "private words" not in out


def test_an_answer_goes_to_the_latest_of_identical_cards(
    script: ModuleType, capsys: pytest.CaptureFixture[str]
) -> None:
    # The first card died with a restart; only the second was ever answered.
    lost = judged("/a", 0.9)
    later = judged("/a", 0.9)
    answered("/a", ASK + "once")
    answered("/a", "card:deny")  # auto mode off: not this package's card
    answered("/a", ASK + "deny", subagent="someone-else")

    script.main([])

    out = capsys.readouterr().out
    assert later in section(out, "approved (likely needless)")
    assert lost in section(out, "no answer")
    assert "  refused: 0\n" in out


def test_one_record_is_shown_whole_only_when_asked_for(
    script: ModuleType, capsys: pytest.CaptureFixture[str]
) -> None:
    wanted = judged("/a\x1b[2J", 0.9)
    judged("/other", 0.9)

    assert script.main([wanted]) == 0

    out = capsys.readouterr().out
    assert "private words about /a" in out and "no answer" in out
    assert "/other" not in out
    assert "\x1b" not in out  # nothing recorded can drive the owner's terminal


def test_long_arguments_are_cut_short(
    script: ModuleType, capsys: pytest.CaptureFixture[str]
) -> None:
    judged("/" + "a" * 500, 0.9)
    script.main([])
    assert "a" * 150 not in capsys.readouterr().out


def test_an_unknown_id_and_a_broken_record_are_said(
    script: ModuleType, capsys: pytest.CaptureFixture[str]
) -> None:
    judged("/a", 0.9)
    (chief_home() / DECISIONS_DIR / "torn.json").write_text("{")

    assert script.main(["nope"]) == 1
    assert "no record nope" in capsys.readouterr().out
    assert script.main([]) == 0
    assert "could not be read: torn.json" in capsys.readouterr().out


def test_an_unreadable_folder_is_not_reported_as_empty(
    script: ModuleType,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def denied(self: Path) -> None:
        raise PermissionError(13, "Permission denied", str(self))

    monkeypatch.setattr(Path, "iterdir", denied)
    assert script.main([]) == 1
    assert "cannot read the records" in capsys.readouterr().out


def test_chiefs_own_shell_is_told_it_cannot_see_them(
    script: ModuleType,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("CHIEF_SANDBOXED", "1")
    assert script.main([]) == 1
    assert "your own terminal" in capsys.readouterr().out


def test_a_held_call_takes_the_answer_given_after_it_was_escalated(
    script: ModuleType, capsys: pytest.CaptureFixture[str]
) -> None:
    held = judged("/a", 0.9)
    for state in ("pending", "held", "once"):
        answered("/a", ASK + state)

    script.main([])

    assert held in section(capsys.readouterr().out, "approved (likely needless)")
