"""``/reload`` setting the plain settings live in the booted daemon."""

import inspect
from collections.abc import AsyncIterator
from datetime import time
from pathlib import Path
from typing import Any

import pytest

from chief.budget import BudgetState
from chief.cron.updates import UPDATE_DESCRIPTION
from chief.peers.envelope import CHIEF
from chief.persistence.models import ScheduleRow
from chief.screen import Screen
from tests.boot.test_reload import Box, _reload_card_then_yes
from tests.fakes import text_turn


@pytest.fixture
async def box(
    tmp_path: Path, sock_path: Path, monkeypatch: pytest.MonkeyPatch
) -> AsyncIterator[Box]:
    box = Box(tmp_path, sock_path)
    monkeypatch.chdir(box.instance)
    yield box
    await box.stop()


async def apply(box: Box, **settings: Any) -> str:
    """Write ``settings``, ``/reload``, approve; returns the card."""
    box.write({}, **settings)
    return await _reload_card_then_yes(box)


def manager(box: Box) -> Any:
    return box.app.dispatcher._manager


def handler(box: Box, name: str) -> Any:
    return box.app.mcp_manager._registry._tools[name].handler


async def nothing_left(box: Box) -> None:
    box.send("/reload")
    assert "needs a restart" not in await box.read("Nothing to reload")


async def test_the_budget_and_the_quiet_hours(box: Box) -> None:
    box.write({})
    await box.start()
    card = await apply(
        box, budget={"cap_usd": 5, "warn_ratio": 0.5}, quiet_hours="22:00-07:00"
    )
    assert "budget.cap_usd: 0.0 -> 5.0" in card
    budget = manager(box)._budget
    assert (await budget.status()).cap == 5
    await budget.record("t1", 3.0)
    assert (await budget.status()).state is BudgetState.WARN
    assert box.app.cron_service._quiet == (time(22), time(7))
    card = await apply(box, budget={"cap_usd": 5, "warn_ratio": 0.5})
    assert "at times that were quiet" in card
    assert box.app.cron_service._quiet is None
    await nothing_left(box)


async def test_compaction(box: Box) -> None:
    box.write({})
    await box.start()
    compactor = manager(box).compactor
    (box.instance / "note.md").write_text("fold it")
    await apply(
        box,
        compaction={
            "ratio": 0.5,
            "limit": 5000,
            "keep_chat": 3,
            "keep_recent": 4,
            "trim_tool_tokens": 50,
            "note_max_tokens": 60,
            "prompt_file": "note.md",
            "message_budget": 70,
            "windows": {"test-model": 1234},
            "default_window": 999,
            "idle_global_s": 120,
            "idle_default_s": 180,
        },
    )
    assert manager(box).compactor is compactor  # every session holds this one
    assert compactor.default_limit == 5000
    assert (compactor._ratio, compactor._keep_chat, compactor._keep_recent) == (
        0.5,
        3,
        4,
    )
    assert compactor._trim_tool_tokens == 50 and compactor._note_max_tokens == 60
    assert compactor._prompt_file == Path("note.md")
    assert compactor._message_budget == 70
    assert await compactor._resolver.resolve("test-model") == 1234
    assert box.app.idle_service.global_s == 120
    box.send("/idle-compact on")
    assert "idle compact: 3m" in await box.read("idle compact:")
    await nothing_left(box)


async def test_what_a_command_changed_is_not_said_to_differ(box: Box) -> None:
    box.write({})
    await box.start()
    box.send("/effort-global high")
    await box.read("default effort set to high")
    box.send("/autocompact default 200k")
    await box.read("Default limit is now")
    box.send("/reload")
    said = await box.read("Nothing to reload")
    assert "needs a restart" not in said


async def test_squad_limits(box: Box) -> None:
    on = {"enabled": True}
    box.write({}, imessage=on, squads={"quiet_minutes": 0})
    await box.start()
    assert box.app.quiet._quiet_seconds == 0
    limits = {
        "max_members": 2,
        "max_concurrent": 3,
        "max_subagents": 4,
        "quiet_minutes": 5,
        "outside_wakes_per_hour": 7,
    }
    card = await apply(box, imessage=on, squads=limits)
    assert "squads.max_members: 6 -> 2" in card
    assert handler(box, "squad").__self__.adder._max_members == 2
    setup = inspect.getclosurevars(handler(box, "chat_setup")).nonlocals["setup"]
    assert setup._max_members == 2
    assert manager(box)._member_semaphore._value == 3
    peers = box.app.peers
    assert peers is not None
    assert peers.member_slots._pool._value == 4
    assert box.app.quiet._quiet_seconds == 300
    assert box.app.quiet._task is not None  # running since boot, off until now
    assert peers.router.wake_limit._per_hour == 7
    await nothing_left(box)


async def test_peers_subagents_and_the_shell(box: Box) -> None:
    box.write({})
    await box.start()
    shell = box.app.shell_service
    assert (await shell.run("t9", "echo 123456789"))["truncated"] is False
    card = await apply(
        box,
        peers={"loop_warn_count": 2, "loop_window_s": 60},
        subagents={"idle_timeout_s": 77},
        shell={"output_limit": 4, "timeout_seconds": 0.5},
    )
    assert "shell.timeout_seconds: 20.0 -> 0.5\n" in card
    peers = box.app.peers
    assert peers is not None
    assert not peers.counter.note(CHIEF, "a") and peers.counter.note(CHIEF, "a")
    assert peers.counter._window == 60
    assert peers.pool.idle_timeout == 77
    # The shell that was already open, not only a new one.
    result = await shell.run("t9", "echo 123456789")
    assert result["stdout"] == "1234" and result["truncated"]
    assert (await shell.run("t9", "sleep 5"))["exit_code"] == 124
    card = await apply(box, shell={"output_limit": 500, "timeout_seconds": 30})
    assert "a command can run longer" in card
    assert (await shell.run("new", "echo 123456789"))["stdout"] == "123456789"


async def test_stream_defaults_and_the_screen_threshold(
    box: Box, monkeypatch: pytest.MonkeyPatch
) -> None:
    screens: list[Screen] = []
    made = Screen.__init__

    def seen(self: Screen, *args: Any, **kwargs: Any) -> None:
        screens.append(self)
        made(self, *args, **kwargs)

    monkeypatch.setattr(Screen, "__init__", seen)
    box.write({})
    await box.start(text_turn("hi"))
    shared = box.app.config.stream_channel_defaults
    card = await apply(
        box,
        stream={"channel_defaults": {"cli": {"tools": True}}},
        typesafe={"screen_tools": ["nothing"], "screen_threshold": 0.5},
    )
    assert 'stream.channel_defaults."web"' in card
    assert box.app.dispatcher._channel_defaults is shared
    assert list(shared) == ["cli"] and shared["cli"].tools
    [screen] = screens
    assert screen._threshold == 0.5
    await nothing_left(box)


async def _update_rows(box: Box) -> list[ScheduleRow]:
    rows = await box.app.cron_service.list_enabled()
    return [row for row in rows if row.description == UPDATE_DESCRIPTION]


async def test_the_update_schedule(box: Box) -> None:
    box.write({})
    await box.start()
    assert await _update_rows(box) == []
    await apply(box, update={"schedule": "0 4 * * *"})
    [row] = await _update_rows(box)
    assert row.spec == "0 4 * * *"
    # Retuned another way: left alone while config.yaml says the same.
    await box.app.cron_service.delete(row.id)
    await apply(box, update={"schedule": "0 4 * * *"}, budget={"cap_usd": 1})
    assert await _update_rows(box) == []
    await apply(box, update={"schedule": "0 5 * * *"}, budget={"cap_usd": 1})
    assert [r.spec for r in await _update_rows(box)] == ["0 5 * * *"]
    await apply(box, budget={"cap_usd": 1})
    assert await _update_rows(box) == []
    card = await apply(
        box, update={"schedule": "0 6 * * *", "autonomy": "off"}, budget={"cap_usd": 1}
    )
    assert "no update check is scheduled" in card
    assert await _update_rows(box) == []


async def test_an_update_schedule_that_could_not_be_written_is_asked_for_again(
    box: Box, monkeypatch: pytest.MonkeyPatch
) -> None:
    box.write({})
    await box.start()

    async def broken(**kwargs: Any) -> int:
        raise OSError("disk is full")

    monkeypatch.setattr(box.app.cron_service, "create", broken)
    box.write({}, update={"schedule": "0 4 * * *"})
    box.send("/reload")
    box.send(f"yes {(await box.card())[1]}")
    said = await box.read("[chief] Reload:")
    assert "update.schedule was not applied" in said
    assert "OSError; the daemon log says why" in said and "disk is full" not in said
    monkeypatch.undo()
    assert "update.schedule" in await _reload_card_then_yes(box)
    assert len(await _update_rows(box)) == 1
