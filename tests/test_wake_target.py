"""Wake targets: which session a monitor/schedule wakes, and the tool replies."""

from typing import Any

import pytest
from sqlalchemy import update
from sqlalchemy.ext.asyncio import AsyncEngine

from chief.adapters.base import Message
from chief.cron.service import CronService
from chief.persistence.db import make_session_factory
from chief.persistence.models import ScheduleRow, Stored, stored_words
from chief.persistence.store import MessageStore
from chief.tools import ToolContext
from chief.wake_target import (
    COMMAND_TARGET_ERROR,
    RetargetStatus,
    delete_reply,
    retarget_reply,
)

CTX = ToolContext(thread_key="cli:home", channel="cli")


async def test_no_target_uses_the_callers_own_thread(
    engine: AsyncEngine, store: MessageStore
) -> None:
    resolved = await store.resolve_wake_target(None, "cli", "cli:home")
    assert resolved == ("cli", "cli:home")


async def test_known_target_keeps_its_own_channel(
    engine: AsyncEngine, store: MessageStore
) -> None:
    await store.ensure_session("imessage:+1", "imessage")
    resolved = await store.resolve_wake_target("imessage:+1", "cli", "cli:home")
    # The target's stored channel wins over the caller's — routes to imessage.
    assert resolved == ("imessage", "imessage:+1")


async def test_unknown_target_is_rejected_and_creates_nothing(
    engine: AsyncEngine, store: MessageStore
) -> None:
    resolved = await store.resolve_wake_target("web:ghost", "cli", "cli:home")
    assert resolved is None
    # No session was silently registered for the unknown target.
    assert await store.channel("web:ghost") is None


async def _retarget_ok(
    row_id: int,
    target: str | None,
    channel: str,
    thread: str,
    stored: Stored | None,
) -> tuple[RetargetStatus, str]:
    return "ok", target or thread


async def test_retarget_reply_needs_a_context_and_an_int_id() -> None:
    no_ctx = await retarget_reply("monitor", None, 1, None, _retarget_ok)
    assert no_ctx == "error: retarget needs a session context"
    bad_id = await retarget_reply("monitor", CTX, "1", None, _retarget_ok)
    assert bad_id == "error: retarget needs monitor_id"
    ok = await retarget_reply("schedule", CTX, 3, "web:x", _retarget_ok)
    assert ok == "schedule #3 now wakes web:x"


async def test_retarget_reply_maps_every_failure_status() -> None:
    replies = {}
    for status in ("missing", "command", "unknown-target"):

        async def fail(*_: object, s: Any = status) -> tuple[RetargetStatus, str]:
            return s, ""

        replies[status] = await retarget_reply("schedule", CTX, 1, "web:g", fail)
    assert replies == {
        "missing": "error: no such schedule",
        "command": COMMAND_TARGET_ERROR,
        "unknown-target": "error: no such session 'web:g'",
    }


async def test_delete_reply() -> None:
    async def gone(row_id: int) -> bool:
        return row_id == 1

    assert await delete_reply("monitor", "1", gone) == "error: delete needs monitor_id"
    assert await delete_reply("monitor", 1, gone) == "monitor #1 deleted"
    assert await delete_reply("monitor", 2, gone) == "error: no such monitor"


async def test_a_row_that_changes_while_its_new_target_is_looked_up_is_not_moved(
    engine: AsyncEngine, store: MessageStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    await store.ensure_session("web:x", "web")
    factory = make_session_factory(engine)
    service = CronService(factory, _nothing_fires, None)
    row_id = await service.create(
        description="d",
        spec="@every 60",
        wake_channel="cli",
        wake_thread="cli:home",
        prompt="shown",
    )
    row = await service.find(row_id)
    assert row is not None
    look_up = service.store.resolve_wake_target

    async def swapped(*args: Any) -> tuple[str, str] | None:
        async with factory() as db:
            await db.execute(update(ScheduleRow).values(prompt="other"))
            await db.commit()
        return await look_up(*args)

    monkeypatch.setattr(service.store, "resolve_wake_target", swapped)
    asked = (row_id, "web:x", "cli", "cli:home", stored_words(row))
    assert await service.retarget(*asked) == ("changed", "")
    after = await service.find(row_id)
    assert after is not None and after.wake_thread == "cli:home"


async def _nothing_fires(message: Message) -> None:
    """Stands in for the dispatcher; no schedule fires here."""
