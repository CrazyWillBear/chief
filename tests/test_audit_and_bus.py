"""Audit log JSONL append; event bus delivery and failure isolation."""

import json
from datetime import UTC, datetime
from pathlib import Path

from chief.audit import AuditLog
from chief.bus import Event, EventBus


def test_audit_appends_json_lines(tmp_path: Path) -> None:
    log = AuditLog(tmp_path / "audit.jsonl")
    log.record("tool_call", tool="echo", outcome="list:approved")
    log.record("gate", decision="never")
    lines = (tmp_path / "audit.jsonl").read_text().splitlines()
    assert len(lines) == 2
    first = json.loads(lines[0])
    assert first["kind"] == "tool_call"
    assert first["tool"] == "echo"
    assert "ts" in first


def test_since_returns_one_kind_at_or_after_the_cutoff(tmp_path: Path) -> None:
    path = tmp_path / "audit.jsonl"
    lines = [
        {"ts": "2026-12-29T23:59:00+00:00", "kind": "classifier_save", "n": 1},
        {"ts": "2026-12-30T00:00:00+00:00", "kind": "gate", "n": 2},
        {"ts": "2026-12-30T00:01:00+00:00", "kind": "classifier_save", "n": 3},
    ]
    path.write_text("".join(json.dumps(line) + "\n" for line in lines))
    log = AuditLog(path)

    found = log.since("classifier_save", datetime(2026, 12, 30, tzinfo=UTC))

    assert [entry["n"] for entry in found] == [3]


def test_since_skips_lines_it_cannot_read(tmp_path: Path) -> None:
    path = tmp_path / "audit.jsonl"
    path.write_text(
        '{"ts": "2026-12-30T00:01:00+00:00", "kind": "classifier_save", "n": 1}\n'
        '{"ts": "2026-12-30T00:0\n'  # torn by a crash mid-write
        '{"kind": "classifier_save", "n": 2}\n'  # no time
        '{"ts": "soon", "kind": "classifier_save", "n": 3}\n'  # not a time
        '[1, "classifier_save"]\n'
        '{"n": 4, "kind": "classifier_save", "ts": "2026-12-30T00:02:00+00:00"}\n'
    )

    found = AuditLog(path).since("classifier_save", datetime(2026, 12, 30, tzinfo=UTC))

    assert [entry["n"] for entry in found] == [1, 4]


def test_since_is_empty_before_anything_is_recorded(tmp_path: Path) -> None:
    log = AuditLog(tmp_path / "audit.jsonl")

    assert log.since("classifier_save", datetime(2026, 1, 1, tzinfo=UTC)) == []


async def test_bus_delivers_to_all_subscribers() -> None:
    bus = EventBus()
    seen: list[str] = []

    async def a(event: Event) -> None:
        seen.append(f"a:{event.type}")

    async def b(event: Event) -> None:
        seen.append(f"b:{event.type}")

    bus.subscribe(a)
    unsubscribe_b = bus.subscribe(b)
    await bus.publish(Event(type="x", channel="cli", payload={}))
    unsubscribe_b()
    await bus.publish(Event(type="y", channel="cli", payload={}))
    assert seen == ["a:x", "b:x", "a:y"]


async def test_bus_isolates_a_failing_handler() -> None:
    bus = EventBus()
    seen: list[str] = []

    async def bad(event: Event) -> None:
        raise RuntimeError("boom")

    async def good(event: Event) -> None:
        seen.append(event.type)

    bus.subscribe(bad)
    bus.subscribe(good)
    await bus.publish(Event(type="x", channel="cli", payload={}))
    assert seen == ["x"]
