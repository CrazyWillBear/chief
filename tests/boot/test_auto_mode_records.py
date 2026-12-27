"""Auto mode's decision records through the real daemon.

Only the model and TypeSafe's transport are stubbed; the sandbox test runs the
real shell in the real sandbox.
"""

import importlib
import logging
import os
import time
from pathlib import Path
from typing import Any

import pytest

from chief.config import Config
from chief.decision_records import DECISIONS_DIR, DecisionRecords
from chief.home import chief_home, code_dir
from chief.tools.shell.sandbox import probe_sandbox
from tests.boot.auto_mode import install_auto_mode
from tests.boot.test_app import web_cockpit
from tests.boot.test_auto_mode_checks import CHECKS, JUDGE, cockpit, write
from tests.fakes import FakeProvider, text_turn, tool_turn
from tests.tools.test_shell_sandbox import require_sandbox

PACKAGE = code_dir() / "packages" / "auto-tool-approval"
THRESHOLDS = dict(zip(CHECKS, (0.6, 0.3, 0.6, 0.65, 0.4, 0.6, 0.6), strict=True))


def folder() -> Path:
    return chief_home() / DECISIONS_DIR


def records() -> list[dict[str, Any]]:
    found, unreadable = DecisionRecords(folder()).read()
    assert unreadable == []
    return sorted(found.values(), key=lambda record: record["ts"])


def scored(**scores: float) -> dict[str, dict[str, float]]:
    return {
        name: {"score": scores.get(name, 0.0), "threshold": threshold}
        for name, threshold in THRESHOLDS.items()
    }


async def test_each_judged_call_leaves_one_record_of_what_was_really_used(
    tmp_path: Path, sock_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    out = tmp_path / "out.txt"
    junk = [text_turn(reply) for reply in ("?", "?", "?")]
    script = [
        write(out, "ran"),
        text_turn("done"),
        write(out, "carded"),
        text_turn("asked"),
        write(out, "model"),
        text_turn("NONE"),
        text_turn("done"),
        write(out, "failed"),
        *junk,
        text_turn("asked"),
    ]
    async with cockpit(tmp_path, sock_path, monkeypatch, script) as box:
        box.scores = {"leak": 0.29}
        assert await box.say("one") == []
        box.scores = {"leak": 0.9}
        assert len(await box.say("two")) == 1
        box.scores = 500
        assert await box.say("three") == []
        assert len(await box.say("four")) == 1

        ran, carded, model, failed = records()
        assert [ran["input"], carded["input"]] == [
            body["state"]["text"] for body in box.asked[:2]
        ]
        sent = [
            call[1]["content"]
            for call, name in zip(box.provider.calls, box.provider.models, strict=True)
            if name == JUDGE
        ]
        assert model["input"] == sent[0] and failed["input"] == sent[-1]

    assert ran["tool"] == "write_file" and ran["thread"] == "web:t1"
    assert ran["arguments"] == {"path": str(out), "content": "ran"}
    assert (ran["answered_by"], ran["checks"], ran["tripped"]) == (
        "typesafe",
        scored(leak=0.29),
        [],
    )
    assert (carded["checks"], carded["tripped"]) == (scored(leak=0.9), ["leak"])
    assert model["answered_by"] == "model" and model["tripped"] == []
    assert model["checks"]["leak"] == {"score": None, "threshold": 0.3}
    assert (failed["answered_by"], failed["checks"]) == (None, {})


async def test_the_owners_answers_show_in_the_report(
    tmp_path: Path,
    sock_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    out = tmp_path / "out.txt"
    script = [
        turn
        for content, last in (("yes", "done"), ("no", "stopped"))
        for turn in (write(out, content), text_turn("asked"), text_turn(last))
    ]
    async with cockpit(tmp_path, sock_path, monkeypatch, script) as box:
        box.scores = {"leak": 0.9}
        await box.say("one")
        await box.answer(1, "yes")
        await box.say("two")
        await box.answer(2, "no")
    monkeypatch.syspath_prepend(str(PACKAGE))
    monkeypatch.delenv("CHIEF_SANDBOXED", raising=False)
    report = importlib.import_module("report_decisions")
    monkeypatch.setattr(
        report, "load_config", lambda: Config(db_path=tmp_path / "chief.db")
    )

    assert report.main([]) == 0

    said = capsys.readouterr().out
    assert "  approved (likely needless): 1\n  refused: 1\n  no answer: 0\n" in said


async def test_nothing_is_recorded_for_a_call_the_judge_does_not_see(
    tmp_path: Path, sock_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    script = [
        write(tmp_path / "out.txt", "x" * 20_000),  # too long to judge
        text_turn("a"),
        write(Path("config.yaml")),  # the floor
        text_turn("a"),
        write(tmp_path / "out.txt"),  # auto mode off
        text_turn("a"),
    ]
    async with cockpit(tmp_path, sock_path, monkeypatch, script) as box:
        assert len(await box.say("one")) == 1
        assert len(await box.say("two")) == 1
        await box.command("/auto-mode off")
        await box.say("three")
        assert box.asked == []
    assert records() == []


async def test_a_record_that_cannot_be_written_changes_no_decision(
    tmp_path: Path,
    sock_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    out = tmp_path / "out.txt"
    script = [
        write(out, "ran"),
        text_turn("done"),
        write(out, "carded"),
        text_turn("asked"),
    ]
    async with cockpit(tmp_path, sock_path, monkeypatch, script) as box:
        folder().rmdir()
        folder().write_text("in the way")
        with caplog.at_level(logging.WARNING):
            assert await box.say("one") == []
            box.scores = {"leak": 0.9}
            [card] = await box.say("two")
        assert "leak" in card["note"]
        assert out.read_text() == "ran"
    assert caplog.text.count("could not record") == 2


@pytest.mark.parametrize("installed", [True, False])
async def test_old_records_go_at_the_next_boot_with_auto_mode_off_or_gone(
    tmp_path: Path, sock_path: Path, monkeypatch: pytest.MonkeyPatch, installed: bool
) -> None:
    monkeypatch.chdir(chief_home())
    settings = {}
    if installed:
        settings["classifiers_dir"] = install_auto_mode(tmp_path, monkeypatch)
    folder().mkdir(parents=True)
    for name, days in (("old.json", 8), ("young.json", 6)):
        (folder() / name).write_text("{}")
        written = time.time() - days * 24 * 3600
        os.utime(folder() / name, (written, written))

    async with web_cockpit(tmp_path, sock_path, FakeProvider([]), **settings):
        assert [p.name for p in folder().iterdir()] == ["young.json"]


async def test_the_agents_shell_and_file_tools_cannot_reach_the_records(
    tmp_path: Path, sock_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    require_sandbox(await probe_sandbox(tmp_path / "probe", (), (), (), enabled=True))
    monkeypatch.chdir(chief_home())
    record = folder() / "kept.json"
    record.parent.mkdir(parents=True)
    record.write_text("SENTINEL")
    planted = folder() / "planted.json"
    calls = [
        tool_turn(
            "shell",
            {
                "command": f"cat {folder()}/*; echo x > {planted} && echo wrote;"
                f" rm -f {record} && echo removed; mv {folder()} moved && echo moved"
            },
        ),
        tool_turn("read_file", {"path": str(record)}),
        tool_turn("edit_file", {"path": str(record), "old": "SEN", "new": "x"}),
        tool_turn("write_file", {"path": str(planted), "content": "x"}),
    ]
    script = [turn for call in calls for turn in (call, text_turn("ok"))]
    # A card's outcome arrives as a turn of its own.
    script.insert(6, text_turn("ok"))
    script.append(text_turn("ok"))
    told = []
    async with cockpit(tmp_path, sock_path, monkeypatch, script) as box:
        assert await box.say("shell") == []
        told.append(box.told())
        assert await box.say("read") == []
        told.append(box.told())
        for card, text in enumerate(("edit", "write"), start=1):
            assert len(await box.say(text)) == 1  # the floor, before the tool
            await box.answer(card, "yes")
            told.append(box.told())

    shell, read, edit, written = told
    for word in ("SENTINEL", "wrote\\n", "removed\\n", "moved\\n"):
        assert word not in shell
    assert "SENTINEL" not in read
    assert "may not read it" in read and "may not read it" in edit
    assert "may not write it" in written
    assert record.read_text() == "SENTINEL" and not planted.exists()
