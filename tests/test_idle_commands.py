"""``/idle-compact``: the owner's controls for idle compaction."""

from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from chief.adapters.base import Message
from chief.agent.idle_compact import IdleCompactService
from chief.config import load_config
from chief.idle_commands import (
    IdleCompactCommand,
    format_duration,
    parse_duration,
    save_compaction,
)
from chief.persistence.session_files import SessionFiles
from chief.persistence.store import MessageStore
from tests.agent.test_idle_compact import service_for

THREAD_USAGE = (
    "usage: /idle-compact [on|<duration>|off|clear]"
    " — a duration is like 30m, 2h or 1h30m, at least 1m"
)
GLOBAL_USAGE = (
    "usage: /idle-compact global [on|<duration>|off] [override]"
    " — a duration is like 30m, 2h or 1h30m, at least 1m"
)


@pytest.fixture
def config_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.chdir(tmp_path)  # /idle-compact global writes ./config.yaml
    return tmp_path


def message(thread: str = "web:a") -> Message:
    return Message(channel="web", sender="owner", thread_key=thread, text="/x")


def setup(
    store: MessageStore, *, global_s: int = 0
) -> tuple[IdleCompactCommand, IdleCompactService]:
    service, manager, _ = service_for(store, [], global_s=global_s)
    return IdleCompactCommand(service, manager, store, default_s=3600), service


async def say(command: IdleCompactCommand, args: str, thread: str = "web:a") -> str:
    return await command.handle(args, message(thread))


@pytest.mark.parametrize(
    ("text", "seconds"),
    [
        ("90s", 90),
        ("30m", 1800),
        ("2h", 7200),
        ("1h30m", 5400),
        ("1m", 60),
        ("60S", 60),
        ("45s", None),  # under a minute
        ("0m", None),
        ("", None),
        ("30", None),
        ("1.5h", None),
        ("-5m", None),
        ("30m1h", None),
        ("1h 30m", None),
        ("soon", None),
    ],
)
def test_parse_duration(text: str, seconds: int | None) -> None:
    assert parse_duration(text) == seconds


@pytest.mark.parametrize(
    ("seconds", "text"),
    [(60, "1m"), (90, "1m30s"), (1800, "30m"), (3600, "1h"), (5400, "1h30m")],
)
def test_format_duration(seconds: int, text: str) -> None:
    assert format_duration(seconds) == text


async def test_it_reports_off_by_default(store: MessageStore) -> None:
    command, _ = setup(store)
    assert await say(command, "") == "idle compact: off (global)"


async def test_a_thread_can_turn_it_on_for_itself(store: MessageStore) -> None:
    command, _ = setup(store)
    await store.ensure_session("web:a", "web")
    assert await say(command, "30m") == (
        "idle compact: 30m (this thread) — starts after its next turn"
    )
    await store.mark_turn_ended("web:a", datetime.now(UTC) - timedelta(minutes=7))
    assert await say(command, "") == (
        "idle compact: 30m (this thread) — compacts in 23m"
    )
    stamp = datetime.now(UTC) - timedelta(hours=2)
    await store.mark_turn_ended("web:a", stamp)
    assert (await say(command, "")).endswith("— due, compacts at the next check")
    await store.mark_idle_compacted("web:a", stamp)
    assert await say(command, "") == (
        "idle compact: 30m (this thread) — already compacted, waits for the next turn"
    )


async def test_on_uses_the_configured_default_and_off_pins_it_off(
    store: MessageStore,
) -> None:
    command, _ = setup(store, global_s=7200)
    assert (await say(command, "on")).startswith("idle compact: 1h (this thread)")
    assert await say(command, "off") == "idle compact: off (this thread)"
    assert (await store.idle_state("web:a")).setting == 0  # type: ignore[union-attr]


async def test_clear_makes_the_thread_follow_the_global_again(
    store: MessageStore,
) -> None:
    command, _ = setup(store, global_s=7200)
    await say(command, "off")
    assert (await say(command, "clear")).startswith("idle compact: 2h (global)")
    assert (await store.idle_state("web:a")).setting is None  # type: ignore[union-attr]


async def test_a_thread_setting_works_in_a_thread_with_no_row_yet(
    store: MessageStore,
) -> None:
    command, _ = setup(store)
    await say(command, "1h", thread="web:brand-new")
    assert await store.idle_pins() == {"web:brand-new": 3600}


async def test_a_thread_setting_seeds_a_new_threads_instructions_file(
    store: MessageStore,
) -> None:
    command, _ = setup(store)
    await say(command, "1h", thread="web:brand-new")
    assert SessionFiles().instructions_path("web:brand-new").exists()


@pytest.mark.parametrize("args", ["45s", "soon", "30m extra", "clear 30m", "5"])
async def test_a_bad_thread_argument_gets_the_usage_line(
    store: MessageStore, args: str
) -> None:
    command, _ = setup(store)
    assert await say(command, args) == THREAD_USAGE
    assert await store.idle_pins() == {}


async def test_global_status_shows_the_pinned_threads(store: MessageStore) -> None:
    command, _ = setup(store, global_s=7200)
    await say(command, "off", thread="web:quiet")
    await say(command, "30m", thread="web:chatty")
    assert await say(command, "global") == (
        "idle compact is 2h globally\nstill off: web:quiet\nstill on 30m: web:chatty"
    )


async def test_turning_global_on_persists_it_and_warns(
    store: MessageStore, config_dir: Path
) -> None:
    command, service = setup(store)
    reply = await say(command, "global 2h")
    assert reply.splitlines()[0] == "idle compact is now 2h globally"
    assert "every idle thread" in reply and "group chats" in reply
    assert "subagents" in reply
    assert service.global_s == 7200
    assert load_config(config_dir / "config.yaml").compaction_idle_global_s == 7200


async def test_global_on_uses_the_default_and_off_needs_no_warning(
    store: MessageStore, config_dir: Path
) -> None:
    command, service = setup(store)
    assert (await say(command, "global on")).startswith(
        "idle compact is now 1h globally"
    )
    assert service.global_s == 3600
    assert await say(command, "global off") == "idle compact is now off globally"
    assert service.global_s == 0
    assert load_config(config_dir / "config.yaml").compaction_idle_global_s == 0


async def test_override_clears_every_threads_own_setting(
    store: MessageStore, config_dir: Path
) -> None:
    command, _ = setup(store)
    await say(command, "off", thread="web:b")
    await say(command, "30m", thread="web:a")
    reply = await say(command, "global 2h override")
    assert reply.splitlines()[0] == "idle compact is now 2h globally"
    assert reply.splitlines()[-1] == "cleared session overrides: web:a, web:b"
    assert await store.idle_pins() == {}


def test_save_compaction_writes_one_key_and_reports_a_failure(
    config_dir: Path,
) -> None:
    assert save_compaction("idle_global_s", 60) is None
    assert load_config(config_dir / "config.yaml").compaction_idle_global_s == 60
    (config_dir / "config.yaml").write_text("compaction:\n  ratio: 5\n")  # invalid
    error = save_compaction("idle_global_s", 90)
    assert error is not None
    assert error.startswith("could not save to config.yaml, nothing changed:")


async def test_a_global_that_cannot_be_saved_changes_nothing(
    store: MessageStore, config_dir: Path
) -> None:
    (config_dir / "config.yaml").write_text("compaction:\n  ratio: 5\n")  # invalid
    command, service = setup(store)
    reply = await say(command, "global 2h")
    assert reply.startswith("could not save to config.yaml, nothing changed:")
    assert service.global_s == 0


@pytest.mark.parametrize("args", ["global 45s", "global soon", "global on overide"])
async def test_a_bad_global_argument_gets_the_usage_line(
    store: MessageStore, args: str
) -> None:
    command, service = setup(store)
    assert await say(command, args) == GLOBAL_USAGE
    assert service.global_s == 0
