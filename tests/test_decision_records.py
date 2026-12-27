"""Auto mode's decision records: who can read them, and when they go."""

import asyncio
import errno
import json
import logging
import os
import stat
import time
from pathlib import Path

import pytest

from chief.classifier_checks import Check, Checked
from chief.decision_records import DecisionRecords
from chief.provider.base import ToolCall
from chief.tools import ToolContext

LEAK = Check("leak", "Does it leak?", 0.3, "leaks data")
CALL = ToolCall(id="1", name="write_file", arguments={"path": "/tmp/notes"})
DAY = 24 * 3600


def add(records: DecisionRecords, checked: Checked | None = None) -> None:
    records.add(CALL, ToolContext("web:x", "web", "sub-1"), "the input", checked)


def age(path: Path, seconds: float) -> None:
    written = time.time() - seconds
    os.utime(path, (written, written))


def test_a_record_holds_what_was_judged_and_only_its_owner_reads_it(
    tmp_path: Path,
) -> None:
    records = DecisionRecords(tmp_path / "records")
    old_mask = os.umask(0)
    try:
        add(records, Checked((LEAK,), (LEAK,), {"leak": 0.4}))
    finally:
        os.umask(old_mask)

    [(name, record)] = records.read()[0].items()
    [path] = (tmp_path / "records").iterdir()
    assert path.name == f"{name}.json"
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert stat.S_IMODE(path.parent.stat().st_mode) == 0o700
    assert record.pop("ts")
    assert record == {
        "thread": "web:x",
        "subagent": "sub-1",
        "tool": "write_file",
        "arguments": {"path": "/tmp/notes"},
        "input": "the input",
        "answered_by": "typesafe",
        "checks": {"leak": {"score": 0.4, "threshold": 0.3}},
        "tripped": ["leak"],
    }


@pytest.mark.parametrize(
    ("checked", "answered_by", "checks"),
    [
        (Checked((LEAK,), ()), "model", {"leak": {"score": None, "threshold": 0.3}}),
        (None, None, {}),
    ],
)
def test_a_record_says_who_answered(
    tmp_path: Path, checked: Checked | None, answered_by: str | None, checks: object
) -> None:
    records = DecisionRecords(tmp_path)
    add(records, checked)
    [record] = records.read()[0].values()
    assert (record["answered_by"], record["checks"]) == (answered_by, checks)


def test_a_sweep_deletes_only_what_is_seven_days_old(tmp_path: Path) -> None:
    for name, seconds in (("old", 7 * DAY + 1), ("young", 7 * DAY - 60)):
        (tmp_path / name).write_text("{}")
        age(tmp_path / name, seconds)

    DecisionRecords(tmp_path).sweep()

    assert [p.name for p in tmp_path.iterdir()] == ["young"]


async def test_records_are_swept_at_once_and_then_with_no_calls(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("chief.decision_records._SWEEP_SECONDS", 0.01)
    (tmp_path / "before").write_text("{}")
    age(tmp_path / "before", 8 * DAY)
    records = DecisionRecords(tmp_path)

    records.start()
    await asyncio.sleep(0)
    assert list(tmp_path.iterdir()) == []

    (tmp_path / "later").write_text("{}")
    age(tmp_path / "later", 8 * DAY)
    async with asyncio.timeout(5):
        while list(tmp_path.iterdir()):
            await asyncio.sleep(0.01)
    await records.stop()


def test_a_full_disk_is_logged_and_not_raised(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    def full(*args: object, **kwargs: object) -> None:
        raise OSError(errno.ENOSPC, "No space left on device")

    monkeypatch.setattr("tempfile.mkstemp", full)
    with caplog.at_level(logging.WARNING):
        add(DecisionRecords(tmp_path))
    assert "could not record" in caplog.text
    assert "the input" not in caplog.text


def test_a_broken_record_is_named_and_still_swept(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    (tmp_path / "torn.json").write_text(json.dumps({"ts": "x"})[:4])
    records = DecisionRecords(tmp_path)
    add(records)

    found, unreadable = records.read()

    assert len(found) == 1 and unreadable == ["torn.json"]
    assert "torn.json" in caplog.text
    age(tmp_path / "torn.json", 8 * DAY)
    records.sweep()
    assert not (tmp_path / "torn.json").exists()


def test_a_file_that_cannot_be_deleted_is_logged(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    (tmp_path / "stuck").mkdir()
    age(tmp_path / "stuck", 8 * DAY)
    DecisionRecords(tmp_path).sweep()
    assert "could not delete" in caplog.text


def test_no_folder_is_no_records(tmp_path: Path) -> None:
    records = DecisionRecords(tmp_path / "absent")
    records.sweep()
    assert records.read() == ({}, [])
