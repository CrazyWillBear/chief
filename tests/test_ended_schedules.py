"""A deleted chat's schedules are forgotten and recorded, and their makers told."""

import json
from pathlib import Path

import pytest
from sqlalchemy.ext.asyncio import AsyncEngine

from chief.adapters.base import Message
from chief.audit import AuditLog
from chief.cron.service import CronService
from chief.ended_schedules import name_left_behind, schedules_ended
from chief.peers.envelope import CHIEF, PeerMessage
from chief.persistence.db import make_session_factory
from chief.persistence.models import ScheduleRow
from chief.persistence.store import MessageStore


async def _wake(message: Message) -> None:
    raise AssertionError("nothing wakes in these tests")


def row(id: int, *, made_by: str | None, command: str | None = None) -> ScheduleRow:
    return ScheduleRow(
        id=id,
        description=f"job {id}",
        spec="@every 60",
        wake_channel="web",
        wake_thread="web:a",
        prompt="" if command else "p",
        command=command,
        made_by=made_by,
    )


class Notes:
    """The chats that exist, and the notes that were left."""

    def __init__(self) -> None:
        self.gone: set[str] = set()
        self.failing: set[str] = set()
        self.sent: list[PeerMessage] = []

    async def channel(self, thread_key: str) -> str | None:
        return None if thread_key in self.gone else "web"

    async def leave_note(self, note: PeerMessage) -> None:
        if note.to in self.failing:
            raise RuntimeError("the router is down")
        self.sent.append(note)


def audit_lines(path: Path) -> list[dict[str, object]]:
    return [json.loads(line) for line in path.read_text().splitlines()]


async def test_each_ended_schedule_is_forgotten_and_audited(
    engine: AsyncEngine, tmp_path: Path
) -> None:
    forgotten: list[int] = []
    cron = CronService(make_session_factory(engine), _wake, on_delete=forgotten.append)
    notes = Notes()
    rows = [row(1, made_by="web:a"), row(2, made_by=None, command="ls")]

    await schedules_ended(
        "web:a",
        rows,
        cron=cron,
        audit=AuditLog(tmp_path / "audit.jsonl"),
        channel=notes.channel,
        leave_note=notes.leave_note,
    )

    assert forgotten == [1, 2]
    assert notes.sent == []
    assert [
        (line["kind"], line["schedule"], line["chat"], line["was"])
        for line in audit_lines(tmp_path / "audit.jsonl")
    ] == [
        ("schedule_ended", 1, "web:a", "#1 [@every 60] job 1 -> wakes web:a"),
        ("schedule_ended", 2, "web:a", "#2 [@every 60] job 2 -> runs `ls`"),
    ]


async def test_each_maker_that_remains_is_told_once_what_ended(
    engine: AsyncEngine, tmp_path: Path
) -> None:
    notes = Notes()
    notes.gone = {"web:gone"}
    rows = [
        row(1, made_by="web:b"),
        row(2, made_by="web:a"),  # the deleted chat's own
        row(3, made_by="web:b", command="ls"),
        row(4, made_by="web:gone"),  # its maker was deleted too
        row(5, made_by=None),
    ]

    await schedules_ended(
        "web:a",
        rows,
        cron=CronService(make_session_factory(engine), _wake),
        audit=AuditLog(tmp_path / "audit.jsonl"),
        channel=notes.channel,
        leave_note=notes.leave_note,
    )

    assert [(note.to, note.sender) for note in notes.sent] == [("web:b", CHIEF)]
    assert notes.sent[0].text == (
        "web:a was deleted, so the schedules you made for it ended:\n"
        "#1 [@every 60] job 1 -> wakes web:a\n"
        "#3 [@every 60] job 3 -> runs `ls`"
    )


async def test_a_note_that_fails_does_not_stop_the_other_makers(
    engine: AsyncEngine, tmp_path: Path
) -> None:
    notes = Notes()
    notes.failing = {"web:b"}

    await schedules_ended(
        "web:a",
        [row(1, made_by="web:b"), row(2, made_by="web:c")],
        cron=CronService(make_session_factory(engine), _wake),
        audit=AuditLog(tmp_path / "audit.jsonl"),
        channel=notes.channel,
        leave_note=notes.leave_note,
    )

    assert [note.to for note in notes.sent] == ["web:c"]


class _FailsOnce(AuditLog):
    """An audit log whose first write finds the disk full."""

    failed = False

    def record(self, kind: str, **data: object) -> None:
        if not self.failed:
            self.failed = True
            raise OSError("no space left on device")
        super().record(kind, **data)


async def test_an_audit_line_that_fails_stops_neither_the_others_nor_the_notes(
    engine: AsyncEngine, tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    notes = Notes()

    await schedules_ended(
        "web:a",
        [row(1, made_by="web:b"), row(2, made_by="web:b")],
        cron=CronService(make_session_factory(engine), _wake),
        audit=_FailsOnce(tmp_path / "audit.jsonl"),
        channel=notes.channel,
        leave_note=notes.leave_note,
    )

    assert [line["schedule"] for line in audit_lines(tmp_path / "audit.jsonl")] == [2]
    assert [note.to for note in notes.sent] == ["web:b"]
    assert "could not audit the end of schedule 1" in caplog.text


class Told:
    """The notices recorded for the owner; none is while ``refusing`` is set."""

    def __init__(self) -> None:
        self.texts: list[str] = []
        self.refusing = False

    async def post(self, text: str) -> bool:
        if self.refusing:
            return False
        self.texts.append(text)
        return True


async def test_a_schedule_left_behind_is_named_to_the_owner_once(
    engine: AsyncEngine, store: MessageStore, cron: CronService, tmp_path: Path
) -> None:
    left = await cron.create(
        description="digest",
        spec="@every 60",
        wake_channel="web",
        wake_thread="web:ghost",
        prompt="p",
    )
    told, marker = Told(), tmp_path / "told"

    await name_left_behind(marker, store, told.post)
    await name_left_behind(marker, store, told.post)

    assert len(told.texts) == 1
    assert f"#{left} [@every 60] digest -> wakes web:ghost" in told.texts[0]
    assert "ask chief to delete it by its number" in told.texts[0]
    assert [row.id for row in await cron.list_enabled()] == [left]


async def test_a_schedule_of_a_chat_that_exists_is_not_named(
    engine: AsyncEngine, store: MessageStore, cron: CronService, tmp_path: Path
) -> None:
    await store.ensure_session("web:a", "web")
    await cron.create(
        description="digest",
        spec="@every 60",
        wake_channel="web",
        wake_thread="web:a",
        prompt="p",
    )
    told, marker = Told(), tmp_path / "told"

    await name_left_behind(marker, store, told.post)

    assert told.texts == []
    assert not marker.exists()


async def test_a_notice_not_recorded_is_tried_again_at_the_next_boot(
    engine: AsyncEngine, store: MessageStore, cron: CronService, tmp_path: Path
) -> None:
    await cron.create(
        description="digest",
        spec="@every 60",
        wake_channel="web",
        wake_thread="web:ghost",
        prompt="p",
    )
    told, marker = Told(), tmp_path / "told"
    told.refusing = True
    await name_left_behind(marker, store, told.post)
    assert not marker.exists()

    told.refusing = False
    await name_left_behind(marker, store, told.post)
    assert len(told.texts) == 1


async def test_a_later_schedule_left_behind_is_named_alone(
    engine: AsyncEngine, store: MessageStore, cron: CronService, tmp_path: Path
) -> None:
    first = await cron.create(
        description="digest",
        spec="@every 60",
        wake_channel="web",
        wake_thread="web:ghost",
        prompt="p",
    )
    told, marker = Told(), tmp_path / "told"
    await name_left_behind(marker, store, told.post)

    later = await cron.create(
        description="weekly",
        spec="@every 60",
        wake_channel="web",
        wake_thread="web:other",
        prompt="p",
    )
    await name_left_behind(marker, store, told.post)

    assert len(told.texts) == 2
    assert f"#{later} " in told.texts[1]
    assert f"#{first} " not in told.texts[1]
