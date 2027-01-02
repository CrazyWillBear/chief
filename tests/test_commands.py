"""Slash commands: deterministic control plane, parsed before any model call."""

from dataclasses import replace
from pathlib import Path

import pytest
from sqlalchemy.ext.asyncio import AsyncEngine

from chief.adapters.base import Message
from chief.agent.compaction import Compactor
from chief.agent.manager import SessionManager
from chief.bus import EventBus
from chief.classifiers import Classifier, ClassifierRegistry
from chief.commands import CommandSet
from chief.config import AliasSpec, load_config
from chief.cron.service import CronService
from chief.dispatch import Dispatcher
from chief.home import code_dir
from chief.monitors.service import MonitorService
from chief.persistence.db import SessionFactory, make_session_factory
from chief.persistence.session_dirs import session_dir
from chief.persistence.store import MessageStore
from chief.provider.base import NOTE_PREFIX, Provider, ProviderError
from chief.provider.sampling import SamplingPolicy
from chief.tools import ToolRegistry
from tests.agent.test_compaction import FixedWindow, chat
from tests.agent.test_squad_link import Link
from tests.fakes import FakeProvider, disk_settings, text_turn
from tests.test_dispatch import RecordingAdapter


def make_commands_with_compactor(
    provider: FakeProvider, store: MessageStore, factory: SessionFactory
) -> tuple[CommandSet, SessionManager]:
    """Like ``make_commands`` but wires a force-only Compactor (huge window, so
    only ``/compact`` ever fires) — for exercising the /compact handler."""
    manager = SessionManager(
        provider=provider,
        tools_factory=lambda thread, channel: ToolRegistry(),
        store=store,
        default_model="default-model",
        system_prompt="s",
        max_concurrent=4,
        compactor=Compactor(provider, "m", FixedWindow(10_000_000), keep_recent=4),
    )
    monitors = MonitorService(
        factory,
        EventBus(),
        _no_wake,
        Classifier(
            FakeProvider([]), ClassifierRegistry(code_dir() / "core-classifiers"), "m"
        ),
    )
    commands = CommandSet(
        manager, monitors, CronService(factory, _no_wake), store=store
    )
    return commands, manager


def make_commands(
    provider: Provider,
    store: MessageStore,
    factory: SessionFactory,
    alias_settings: dict[str, AliasSpec] | None = None,
) -> tuple[CommandSet, SessionManager, MonitorService, CronService]:
    manager = SessionManager(
        provider=provider,
        tools_factory=lambda thread, channel: ToolRegistry(),
        store=store,
        default_model="default-model",
        system_prompt="s",
        max_concurrent=4,
    )
    monitors = MonitorService(
        factory,
        EventBus(),
        _no_wake,
        Classifier(
            FakeProvider([]), ClassifierRegistry(code_dir() / "core-classifiers"), "m"
        ),
    )
    cron = CronService(factory, _no_wake)
    commands = CommandSet(
        manager,
        monitors,
        cron,
        store=store,
        model_aliases=frozenset({"opus"}),
        alias_settings=alias_settings,
    )
    return commands, manager, monitors, cron


async def _no_wake(message: Message) -> None:
    raise AssertionError("unexpected wake")


def msg(text: str) -> Message:
    return Message(channel="cli", sender="owner", thread_key="cli:t", text=text)


async def test_non_command_returns_none(
    engine: AsyncEngine, store: MessageStore
) -> None:
    commands, *_ = make_commands(FakeProvider([]), store, make_session_factory(engine))
    assert await commands.run(msg("hello there")) is None


async def test_unknown_command_points_to_help(
    engine: AsyncEngine, store: MessageStore
) -> None:
    commands, *_ = make_commands(FakeProvider([]), store, make_session_factory(engine))
    assert await commands.run(msg("/bogus")) == "unknown command /bogus — try /help"


async def test_help_lists_commands(engine: AsyncEngine, store: MessageStore) -> None:
    commands, *_ = make_commands(FakeProvider([]), store, make_session_factory(engine))
    reply = await commands.run(msg("/help"))
    assert isinstance(reply, str)
    for name in ("/help", "/monitors", "/schedules", "/model", "/effort", "/compact"):
        assert name in reply


async def test_monitors_and_schedules_listing(
    engine: AsyncEngine, store: MessageStore
) -> None:
    factory = make_session_factory(engine)
    commands, _, monitors, cron = make_commands(FakeProvider([]), store, factory)
    assert await commands.run(msg("/monitors")) == "no monitors"
    assert await commands.run(msg("/schedules")) == "no schedules"
    await monitors.create(
        description="urgent watcher",
        watch_channel="cli",
        wake_channel="cli",
        wake_thread="cli:t",
        predicate={"kind": "code", "field": "text", "pattern": "x"},
    )
    await cron.create(
        description="daily checkin",
        spec="0 9 * * *",
        wake_channel="cli",
        wake_thread="cli:t",
        prompt="hi",
    )
    monitors_reply = await commands.run(msg("/monitors"))
    schedules_reply = await commands.run(msg("/schedules"))
    assert isinstance(monitors_reply, str) and "urgent watcher" in monitors_reply
    assert isinstance(schedules_reply, str) and "daily checkin" in schedules_reply


async def test_model_command_shows_and_sets_with_persistence(
    engine: AsyncEngine, store: MessageStore
) -> None:
    factory = make_session_factory(engine)
    provider = FakeProvider([text_turn("ok")])
    commands, manager, *_ = make_commands(provider, store, factory)
    assert await commands.run(msg("/model")) == "model: default-model (default)"
    reply = await commands.run(msg("/model big/model"))
    assert reply == "model set to big/model for this thread"
    session = await manager.get_or_create("cli:t", "cli")
    assert session.model == "big/model"
    assert disk_settings("cli:t") == {"model": "big/model"}
    assert await commands.run(msg("/model")) == "model: big/model (this thread)"

    # A fresh manager (daemon restart) resumes the override from disk.
    commands2, manager2, *_ = make_commands(provider, store, factory)
    resumed = await manager2.get_or_create("cli:t", "cli")
    assert resumed.model == "big/model"


async def _noop_delta(text: str) -> None:
    pass


async def test_model_default_clears_the_override_and_follows_the_live_default(
    engine: AsyncEngine,
    store: MessageStore,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    factory = make_session_factory(engine)
    provider = FakeProvider([text_turn("1"), text_turn("2"), text_turn("3")])
    commands, manager, *_ = make_commands(provider, store, factory)

    async def turn() -> None:
        session = await manager.get_or_create("cli:t", "cli")
        await session.run_turn("hi", _noop_delta, sender="owner")

    await commands.run(msg("/model opus"))
    await turn()
    assert provider.models[-1] == "opus"

    reply = await commands.run(msg("/model default"))
    assert reply == "model reset to default (default-model) for this thread"
    assert "model" not in disk_settings("cli:t")
    await turn()
    assert provider.models[-1] == "default-model"

    monkeypatch.chdir(tmp_path)  # it writes config.yaml
    manager.change_default_profile(model="y")
    await turn()
    assert provider.models[-1] == "y"
    assert await commands.run(msg("/model")) == "model: y (default)"


async def test_effort_command_shows_sets_and_clears_the_thread_level(
    engine: AsyncEngine, store: MessageStore
) -> None:
    factory = make_session_factory(engine)
    commands, *_ = make_commands(FakeProvider([]), store, factory)
    assert await commands.run(msg("/effort")) == "effort: medium (built-in)"
    assert await commands.run(msg("/effort xhigh")) == (
        "effort set to xhigh for this thread"
    )
    assert await commands.run(msg("/effort")) == "effort: xhigh (this thread)"
    assert disk_settings("cli:t") == {"effort": "xhigh"}
    assert await commands.run(msg("/effort default")) == "effort: medium (built-in)"
    assert "effort" not in disk_settings("cli:t")


async def test_effort_command_reaches_the_next_call_and_off_sends_none(
    engine: AsyncEngine, store: MessageStore
) -> None:
    factory = make_session_factory(engine)
    fake = FakeProvider([text_turn("1"), text_turn("2")])
    policy = SamplingPolicy(fake, {}, lambda model, setting, alias: True)
    commands, manager, *_ = make_commands(policy, store, factory)

    async def turn() -> None:
        session = await manager.get_or_create("cli:t", "cli")
        await session.run_turn("hi", _noop_delta, sender="owner")

    await commands.run(msg("/effort high"))
    await turn()
    assert fake.samplings[-1].effort == "high"

    await commands.run(msg("/effort off"))
    assert disk_settings("cli:t")["effort"] == "off"
    await turn()
    # The policy turns ``off`` into no effort on the wire, so the fake sees None.
    assert fake.samplings[-1].effort is None


async def test_effort_command_shows_the_models_configured_level(
    engine: AsyncEngine, store: MessageStore
) -> None:
    aliases = {"default-model": AliasSpec("proxy", "real", effort="high")}
    factory = make_session_factory(engine)
    commands, *_ = make_commands(FakeProvider([]), store, factory, aliases)
    assert await commands.run(msg("/effort")) == "effort: high (config)"


async def test_effort_command_says_when_config_keeps_effort_off(
    engine: AsyncEngine, store: MessageStore
) -> None:
    aliases = {"default-model": AliasSpec("default", "default-model", effort="off")}
    factory = make_session_factory(engine)
    commands, *_ = make_commands(FakeProvider([]), store, factory, aliases)
    off = "config has default-model effort off"
    assert await commands.run(msg("/effort")) == (
        f"effort: medium (built-in) — not sent: {off}"
    )
    assert await commands.run(msg("/effort high")) == (
        f"effort set to high for this thread — it applies after switching models: {off}"
    )
    assert await commands.run(msg("/effort")) == (
        f"effort: high (this thread) — not sent: {off}"
    )
    assert disk_settings("cli:t")["effort"] == "high"


async def test_effort_command_sees_an_off_learned_into_an_empty_table(
    engine: AsyncEngine, store: MessageStore
) -> None:
    # No aliases at boot: the table is still the one the policy learns into.
    aliases: dict[str, AliasSpec] = {}
    factory = make_session_factory(engine)
    commands, *_ = make_commands(FakeProvider([]), store, factory, aliases)
    aliases["default-model"] = AliasSpec("default", "default-model", effort="off")
    assert await commands.run(msg("/effort")) == (
        "effort: medium (built-in) — not sent: config has default-model effort off"
    )


async def test_model_command_rejects_a_name_that_routes_nowhere(
    engine: AsyncEngine, store: MessageStore
) -> None:
    """The live bug: `/model sonnet` with no sonnet alias wedged the thread.

    It reported success, persisted the override, and then every turn in that
    thread died on `OpenRouter HTTP 400: sonnet is not a valid model ID`.
    """
    factory = make_session_factory(engine)
    commands, manager, *_ = make_commands(FakeProvider([]), store, factory)

    reply = await commands.run(msg("/model sonnet"))

    assert isinstance(reply, str)
    assert reply.startswith("error:")
    assert "opus" in reply, "the error must name a model that does work"
    session = await manager.get_or_create("cli:t", "cli")
    assert session.model == "default-model", "a rejected name must not persist"


async def test_model_command_accepts_a_configured_alias(
    engine: AsyncEngine, store: MessageStore
) -> None:
    factory = make_session_factory(engine)
    commands, manager, *_ = make_commands(FakeProvider([]), store, factory)
    assert await commands.run(msg("/model opus")) == "model set to opus for this thread"
    session = await manager.get_or_create("cli:t", "cli")
    assert session.model == "opus"


async def test_clear_wipes_transcript_and_resets_live_session(
    engine: AsyncEngine, store: MessageStore
) -> None:
    factory = make_session_factory(engine)
    commands, manager, *_ = make_commands(FakeProvider([]), store, factory)
    await store.ensure_session("cli:t", "cli")
    await store.append("cli:t", [{"role": "user", "content": "hi"}])
    session = await manager.get_or_create("cli:t", "cli")  # cache it live

    reply = await commands.run(msg("/clear"))

    assert isinstance(reply, str) and "clear" in reply.lower()
    assert await store.load("cli:t") == []  # transcript gone, row kept
    assert await store.list_sessions()  # session row survives
    # the live session is emptied too, so the next turn starts on no history
    assert await manager.get_or_create("cli:t", "cli") is session
    assert session._messages == []


async def test_clear_refused_mid_turn_says_so_and_keeps_history(
    engine: AsyncEngine, store: MessageStore
) -> None:
    factory = make_session_factory(engine)
    commands, manager, *_ = make_commands(FakeProvider([]), store, factory)
    await store.ensure_session("cli:t", "cli")
    await store.append("cli:t", [{"role": "user", "content": "hi"}])
    session = await manager.get_or_create("cli:t", "cli")

    async with session.lock:  # a turn holds the session
        reply = await commands.run(msg("/clear"))

    assert isinstance(reply, str) and "cleared" not in reply
    assert await store.load("cli:t") != []


async def test_prune_deletes_web_scratch_buffers_only(
    engine: AsyncEngine, store: MessageStore
) -> None:
    factory = make_session_factory(engine)
    commands, manager, *_ = make_commands(FakeProvider([]), store, factory)
    for thread_key, channel in (
        ("web:main", "web"),
        ("web:scratch", "web"),
        ("web:notes", "web"),
        ("imessage:+1", "imessage"),
        ("cli:t", "cli"),
    ):
        await store.ensure_session(thread_key, channel)
    scratch = await manager.get_or_create("web:scratch", "web")  # cache it live

    reply = await commands.run(msg("/prune"))

    assert isinstance(reply, str) and "2" in reply
    threads = {s["thread"] for s in await store.list_sessions()}
    assert threads == {"web:main", "imessage:+1", "cli:t"}
    # a live scratch session is dropped along with its row
    assert await manager.get_or_create("web:scratch", "web") is not scratch


async def test_prune_removes_pruned_buffers_directories(
    engine: AsyncEngine, store: MessageStore
) -> None:
    factory = make_session_factory(engine)
    commands, manager, *_ = make_commands(FakeProvider([]), store, factory)
    for thread_key, channel in (
        ("web:main", "web"),
        ("web:scratch", "web"),
        ("imessage:+1", "imessage"),
    ):
        await manager.set_model(thread_key, channel, "opus")  # gives each a directory
    assert session_dir("web:scratch").exists()

    reply = await commands.run(msg("/prune"))

    assert isinstance(reply, str) and "1" in reply
    assert not session_dir("web:scratch").exists()
    assert session_dir("web:main").exists()
    assert session_dir("imessage:+1").exists()


async def test_prune_skips_a_busy_buffer(
    engine: AsyncEngine, store: MessageStore
) -> None:
    factory = make_session_factory(engine)
    commands, manager, *_ = make_commands(FakeProvider([]), store, factory)
    for thread_key in ("web:scratch", "web:busy"):
        await store.ensure_session(thread_key, "web")
    busy = await manager.get_or_create("web:busy", "web")

    async with busy.lock:  # web:busy is mid-turn — prune must leave it
        reply = await commands.run(msg("/prune"))

    assert isinstance(reply, str)
    assert "pruned 1" in reply and "skipped 1" in reply
    threads = {s["thread"] for s in await store.list_sessions()}
    assert "web:busy" in threads
    assert "web:scratch" not in threads


class _JoinedLate(Link):
    """web:lead began leading a squad after ``/prune`` read who is in one."""

    async def grouped(self) -> set[str]:
        return {"web:member"}


async def test_prune_carries_on_past_a_refused_delete(
    engine: AsyncEngine, store: MessageStore
) -> None:
    factory = make_session_factory(engine)
    commands, manager, *_ = make_commands(FakeProvider([]), store, factory)
    manager.set_squads(_JoinedLate())
    for name in ("one", "two", "three", "lead", "member"):
        await store.ensure_session(f"web:{name}", "web")

    reply = await commands.run(msg("/prune"))

    assert reply == "pruned 3 web buffer(s), kept 2 in squads"
    threads = {s["thread"] for s in await store.list_sessions()}
    assert threads == {"web:lead", "web:member"}


async def test_prune_ends_a_buffers_schedules_and_names_them(
    engine: AsyncEngine, store: MessageStore
) -> None:
    factory = make_session_factory(engine)
    commands, _, _, cron = make_commands(FakeProvider([]), store, factory)
    await store.ensure_session("web:scratch", "web")
    await store.ensure_session("web:standing", "web")
    wake = await cron.create(
        description="digest",
        spec="@every 60",
        wake_channel="web",
        wake_thread="web:standing",
        prompt="p",
    )

    reply = await commands.run(msg("/prune"))

    assert reply == (
        "pruned 2 web buffer(s)\n"
        "web:standing's schedules that ended:\n"
        f"#{wake} [@every 60] digest -> wakes web:standing"
    )
    assert await store.list_sessions() == []
    assert await store.schedules_of("web:standing") == []


async def test_prune_keep_commands_ends_the_wakes_and_keeps_the_commands(
    engine: AsyncEngine, store: MessageStore
) -> None:
    factory = make_session_factory(engine)
    commands, _, _, cron = make_commands(FakeProvider([]), store, factory)
    await store.ensure_session("web:standing", "web")
    wake = await cron.create(
        description="digest",
        spec="@every 60",
        wake_channel="web",
        wake_thread="web:standing",
        prompt="p",
    )
    run_id = await cron.create(
        description="backup",
        spec="@every 60",
        wake_channel="web",
        wake_thread="web:standing",
        command="ls",
    )

    reply = await commands.run(msg("/prune --keep-commands"))

    assert reply == (
        "pruned 1 web buffer(s)\n"
        "web:standing's schedules that ended:\n"
        f"#{wake} [@every 60] digest -> wakes web:standing"
    )
    assert [row.id for row in await cron.list_enabled()] == [run_id]


async def test_prune_reads_a_phones_long_dash_and_refuses_a_misspelt_flag(
    engine: AsyncEngine, store: MessageStore
) -> None:
    factory = make_session_factory(engine)
    commands, _, _, _ = make_commands(FakeProvider([]), store, factory)
    await store.ensure_session("web:scratch", "web")

    assert await commands.run(msg('/prune "')) == (
        "error: a quote is missing its other half"
    )
    usage = "error: usage: /prune [--keep-commands]"
    assert await commands.run(msg("/prune --keep-command")) == usage
    assert [row["thread"] for row in await store.list_sessions()] == ["web:scratch"]

    reply = await commands.run(msg("/prune \N{EM DASH}keep-commands"))
    assert reply == "pruned 1 web buffer(s)"


async def test_prune_leaves_a_guarded_buffer_with_schedules_as_guarded(
    engine: AsyncEngine, store: MessageStore
) -> None:
    factory = make_session_factory(engine)
    commands, manager, _, cron = make_commands(FakeProvider([]), store, factory)
    await store.ensure_session("web:keep", "web")
    await manager.set_shielded("web:keep", True)
    await cron.create(
        description="digest",
        spec="@every 60",
        wake_channel="web",
        wake_thread="web:keep",
        prompt="p",
    )

    reply = await commands.run(msg("/prune"))

    assert reply == "pruned 0 web buffer(s), kept 1 guarded"
    assert await store.schedules_of("web:keep")


async def test_compact_forces_this_thread(
    engine: AsyncEngine, store: MessageStore
) -> None:
    factory = make_session_factory(engine)
    provider = FakeProvider([text_turn("the note")])
    commands, manager = make_commands_with_compactor(provider, store, factory)
    history = chat(20)
    await store.ensure_session("cli:t", "cli")
    await store.append("cli:t", history)
    session = await manager.get_or_create("cli:t", "cli")  # cache it live

    reply = await commands.run(msg("/compact"))

    assert isinstance(reply, str) and reply.startswith("compacted")
    persisted = await store.load("cli:t")
    assert persisted[0]["content"].startswith(NOTE_PREFIX + "the note")
    # the live session was folded too, not just the DB
    assert session._messages[0]["content"].startswith(NOTE_PREFIX + "the note")


async def test_compact_targets_a_named_thread(
    engine: AsyncEngine, store: MessageStore
) -> None:
    factory = make_session_factory(engine)
    provider = FakeProvider([text_turn("group note")])
    commands, manager = make_commands_with_compactor(provider, store, factory)
    await store.ensure_session("+15551234567", "imessage")
    await store.append("+15551234567", chat(20))

    # arrives on a cli: socket thread but names the owner's imessage thread
    reply = await commands.run(msg("/compact thread=+15551234567"))

    assert isinstance(reply, str) and reply.startswith("compacted")
    persisted = await store.load("+15551234567")
    assert persisted[0]["content"].startswith(NOTE_PREFIX + "group note")


async def test_a_guarded_thread_still_compacts(
    engine: AsyncEngine, store: MessageStore
) -> None:
    factory = make_session_factory(engine)
    provider = FakeProvider([text_turn("the note")])
    commands, manager = make_commands_with_compactor(provider, store, factory)
    await store.ensure_session("cli:t", "cli")
    await store.append("cli:t", chat(20))
    await manager.set_shielded("cli:t", True)
    reply = await commands.run(msg("/compact"))
    assert isinstance(reply, str) and reply.startswith("compacted")
    assert "the note" in (await store.load("cli:t"))[0]["content"]


async def test_compact_unknown_thread_reports_cleanly(
    engine: AsyncEngine, store: MessageStore
) -> None:
    commands, _ = make_commands_with_compactor(
        FakeProvider([]), store, make_session_factory(engine)
    )
    reply = await commands.run(msg("/compact thread=no:such"))
    assert reply == "no such thread: no:such"


async def test_compact_text_is_the_focus_for_this_thread(
    engine: AsyncEngine, store: MessageStore
) -> None:
    provider = FakeProvider([text_turn("focused note")])
    commands, _ = make_commands_with_compactor(
        provider, store, make_session_factory(engine)
    )
    await store.ensure_session("cli:t", "cli")
    await store.append("cli:t", chat(20))

    reply = await commands.run(msg("/compact the +1555 deploy plan"))

    assert isinstance(reply, str) and reply.startswith("compacted")
    assert provider.calls[0][-1]["content"].endswith("Focus: the +1555 deploy plan")
    assert (await store.load("cli:t"))[0]["content"].endswith("focused note")


async def test_compact_names_another_thread_and_still_takes_a_focus(
    engine: AsyncEngine, store: MessageStore
) -> None:
    provider = FakeProvider([text_turn("other note")])
    commands, _ = make_commands_with_compactor(
        provider, store, make_session_factory(engine)
    )
    await store.ensure_session("+15551234567", "imessage")
    await store.append("+15551234567", chat(20))

    reply = await commands.run(msg("/compact thread=+15551234567 taxes"))

    assert isinstance(reply, str) and reply.startswith("compacted")
    assert provider.calls[0][-1]["content"].endswith("Focus: taxes")
    assert (await store.load("+15551234567"))[0]["content"].endswith("other note")


async def test_compact_says_when_the_note_could_not_be_written(
    engine: AsyncEngine, store: MessageStore
) -> None:
    provider = FakeProvider([ProviderError("OpenRouter HTTP 500: boom")])
    commands, _ = make_commands_with_compactor(
        provider, store, make_session_factory(engine)
    )
    await store.ensure_session("cli:t", "cli")
    await store.append("cli:t", chat(20))

    reply = await commands.run(msg("/compact"))

    assert isinstance(reply, str) and reply.startswith("compaction failed:")
    assert await store.load("cli:t") == chat(20)


async def test_dispatcher_answers_commands_without_a_turn(
    engine: AsyncEngine, store: MessageStore
) -> None:
    provider = FakeProvider([])
    commands, manager, *_ = make_commands(provider, store, make_session_factory(engine))
    dispatcher = Dispatcher(manager)
    dispatcher.set_commands(commands)
    adapter = RecordingAdapter()
    dispatcher.register(adapter)
    await dispatcher.handle(msg("/help"))
    assert provider.calls == []
    assert len(adapter.sent) == 1
    assert "/monitors" in adapter.sent[0][1]


async def test_context_reports_this_threads_fill(
    engine: AsyncEngine, store: MessageStore
) -> None:
    factory = make_session_factory(engine)
    commands, _ = make_commands_with_compactor(FakeProvider([]), store, factory)
    await store.ensure_session("cli:t", "cli")
    await store.append("cli:t", chat(2))

    reply = await commands.run(msg("/context"))

    assert isinstance(reply, str)
    assert "before compaction" in reply and "4 messages" in reply
    assert "model default-model" in reply


async def test_package_commands_never_shadow_a_builtin(
    engine: AsyncEngine, store: MessageStore
) -> None:
    commands, *_ = make_commands(FakeProvider([]), store, make_session_factory(engine))

    async def mine(args: str, message: Message) -> str:
        return f"mine:{args}"

    assert commands.register_package("pkg", "help", mine) is False
    assert commands.register_package("pkg", "mine", mine) is True
    assert await commands.run(msg("/mine x")) == "mine:x"
    assert "/mine" in commands.palette()


async def test_a_setting_sent_as_a_new_chats_first_message_makes_the_chat(
    engine: AsyncEngine, store: MessageStore
) -> None:
    commands, manager, *_ = make_commands(
        FakeProvider([]), store, make_session_factory(engine)
    )

    await commands.run(msg("/model opus"))

    assert await manager.channel("cli:t") == "cli"
    assert not await manager.create("cli:t", "cli")  # as the next message would
    assert manager.files.model("cli:t") == "opus"


def in_thread(text: str, thread: str) -> Message:
    return replace(msg(text), thread_key=thread)


async def test_model_global_persists_keeps_comments_and_lists_overrides(
    engine: AsyncEngine,
    store: MessageStore,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    monkeypatch.chdir(tmp_path)
    path = tmp_path / "config.yaml"
    path.write_text(
        "# keep me\nmodel_profiles:\n  Everyday:\n"
        "    model: default-model  # inline\ndefault_profile: Everyday\n"
    )
    provider = FakeProvider([text_turn("1"), text_turn("2")])
    commands, manager, *_ = make_commands(provider, store, make_session_factory(engine))
    await commands.run(msg("/model opus"))

    reply = await commands.run(in_thread("/model-global big/model", "cli:u"))

    assert reply == "default model set to big/model\non their own model:\n- cli:t: opus"
    assert load_config(path).default_model == "big/model"
    text = path.read_text()
    assert "# keep me" in text and "# inline" in text
    assert manager.default_model == "big/model"
    for thread in ("cli:u", "cli:t"):
        session = await manager.get_or_create(thread, "cli")
        await session.run_turn("hi", _noop_delta, sender="owner")
    assert provider.models == ["big/model", "opus"]


async def test_model_global_with_no_overrides_says_all_follow(
    engine: AsyncEngine,
    store: MessageStore,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    monkeypatch.chdir(tmp_path)
    commands, *_ = make_commands(FakeProvider([]), store, make_session_factory(engine))

    reply = await commands.run(msg("/model-global big/model"))

    assert reply == "default model set to big/model\nall sessions follow the default"
    assert load_config(tmp_path / "config.yaml").default_model == "big/model"


async def test_model_global_rejects_unknown_name(
    engine: AsyncEngine,
    store: MessageStore,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    monkeypatch.chdir(tmp_path)
    path = tmp_path / "config.yaml"
    original = "models:\n  default: default-model\n"
    path.write_text(original)
    commands, manager, *_ = make_commands(
        FakeProvider([]), store, make_session_factory(engine)
    )

    reply = await commands.run(msg("/model-global sonnet"))

    assert isinstance(reply, str) and reply.startswith("error: ")
    assert path.read_text() == original
    assert manager.default_model == "default-model"


async def test_model_global_config_error_changes_nothing(
    engine: AsyncEngine,
    store: MessageStore,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    monkeypatch.chdir(tmp_path)
    path = tmp_path / "config.yaml"
    original = "models:\n  default: a\nmodels:\n  default: b\n"
    path.write_text(original)
    commands, manager, *_ = make_commands(
        FakeProvider([]), store, make_session_factory(engine)
    )

    reply = await commands.run(msg("/model-global big/model"))

    assert isinstance(reply, str) and reply.startswith("error: ")
    assert path.read_text() == original
    assert manager.default_model == "default-model"


async def test_model_global_write_error_changes_nothing(
    engine: AsyncEngine, store: MessageStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    def disk_full(*_: object, **__: object) -> None:
        raise OSError("disk full")

    monkeypatch.setattr("chief.agent.manager.save_default_profile", disk_full)
    commands, manager, *_ = make_commands(
        FakeProvider([]), store, make_session_factory(engine)
    )

    reply = await commands.run(msg("/model-global big/model"))

    assert reply == "error: disk full"
    assert manager.default_model == "default-model"


async def test_bare_model_global_shows_default(
    engine: AsyncEngine, store: MessageStore
) -> None:
    commands, *_ = make_commands(FakeProvider([]), store, make_session_factory(engine))
    assert await commands.run(msg("/model-global")) == "default model: default-model"


async def test_effort_command_says_when_a_thread_follows_the_default(
    engine: AsyncEngine,
    store: MessageStore,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    aliases = {"opus": AliasSpec("proxy", "real", effort="low")}
    factory = make_session_factory(engine)
    commands, manager, *_ = make_commands(FakeProvider([]), store, factory, aliases)
    monkeypatch.chdir(tmp_path)  # it writes config.yaml
    manager.change_default_profile(effort="high")
    follows = "effort: high (follows the default)"
    assert await commands.run(msg("/effort")) == follows
    await commands.run(msg("/effort xhigh"))
    assert await commands.run(msg("/effort")) == "effort: xhigh (this thread)"
    assert await commands.run(msg("/effort default")) == follows
    await commands.run(msg("/model opus"))
    assert await commands.run(msg("/effort")) == "effort: low (config)"


async def test_effort_global_applies_persists_and_clears(
    engine: AsyncEngine,
    store: MessageStore,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    monkeypatch.chdir(tmp_path)
    path = tmp_path / "config.yaml"
    path.write_text("# keep me\nmodels:\n  default: default-model\n")
    commands, manager, *_ = make_commands(
        FakeProvider([]), store, make_session_factory(engine)
    )
    await commands.run(in_thread("/effort", "cli:u"))
    await commands.run(in_thread("/effort low", "cli:own"))
    await commands.run(in_thread("/model opus", "cli:other"))
    unset = "default effort not set; default-model runs on medium (built-in)"
    assert await commands.run(in_thread("/effort-global", "cli:u")) == unset

    assert await commands.run(in_thread("/effort-global high", "cli:u")) == (
        "default effort set to high for default-model\n1 of 3 chats follows it"
    )
    assert manager.defaults.effort == "high"
    assert load_config(path).default_effort == "high"
    assert "# keep me" in path.read_text()
    assert await commands.run(in_thread("/effort-global", "cli:u")) == (
        "default effort: high, for default-model"
    )

    assert await commands.run(in_thread("/effort-global default", "cli:u")) == (
        "default effort cleared; default-model runs on medium (built-in)"
    )
    assert manager.defaults.effort is None
    assert load_config(path).default_effort is None


async def test_effort_global_off_is_kept_as_off_and_a_model_without_effort_is_named(
    engine: AsyncEngine,
    store: MessageStore,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    monkeypatch.chdir(tmp_path)
    aliases: dict[str, AliasSpec] = {}
    factory = make_session_factory(engine)
    commands, *_ = make_commands(FakeProvider([]), store, factory, aliases)
    await commands.run(msg("/effort-global off"))
    assert load_config(tmp_path / "config.yaml").default_effort == "off"
    aliases["default-model"] = AliasSpec("default", "default-model", effort="off")
    assert await commands.run(msg("/effort-global")) == (
        "default effort: off, for default-model"
        " — not sent: config has default-model effort off"
    )


async def test_effort_global_shows_what_is_set_after_a_refusal_and_retries_a_save(
    engine: AsyncEngine,
    store: MessageStore,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    monkeypatch.chdir(tmp_path)
    commands, manager, *_ = make_commands(
        FakeProvider([]), store, make_session_factory(engine)
    )
    await commands.run(msg("/effort-global xhigh"))
    manager.defaults.refused("default-model", "xhigh")

    shown = "default effort: xhigh, for default-model"
    assert await commands.run(msg("/effort-global")) == shown
    assert await commands.run(msg("/effort")) == "effort: medium (follows the default)"
    await commands.run(msg("/model-global big/model"))
    assert await commands.run(msg("/effort-global")) == (
        "default effort: xhigh, for big/model"
    )
    assert await commands.run(msg("/effort")) == "effort: xhigh (follows the default)"

    await commands.run(msg("/model-global default-model"))
    await commands.run(msg("/effort-global xhigh"))
    assert await commands.run(msg("/effort")) == "effort: xhigh (follows the default)"


@pytest.mark.parametrize(
    ("text", "sender", "reply"),
    [
        ("/effort-global high", "peer", "error: only the owner can "),
        ("/effort-global", "system", "error: only the owner can "),
        ("/effort-global very high", "owner", "error: an effort is one word"),
    ],
)
async def test_effort_global_refuses_and_changes_nothing(
    engine: AsyncEngine,
    store: MessageStore,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    text: str,
    sender: str,
    reply: str,
) -> None:
    monkeypatch.chdir(tmp_path)
    commands, manager, *_ = make_commands(
        FakeProvider([]), store, make_session_factory(engine)
    )
    answer = await commands.run(replace(msg(text), sender=sender))
    assert isinstance(answer, str) and answer.startswith(reply)
    assert manager.defaults.effort is None
    assert not (tmp_path / "config.yaml").exists()


async def test_effort_global_write_error_changes_nothing(
    engine: AsyncEngine, store: MessageStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    def disk_full(*_: object, **__: object) -> None:
        raise OSError("disk full")

    monkeypatch.setattr("chief.agent.manager.save_default_profile", disk_full)
    commands, manager, *_ = make_commands(
        FakeProvider([]), store, make_session_factory(engine)
    )
    assert await commands.run(msg("/effort-global high")) == "error: disk full"
    assert manager.defaults.effort is None


async def test_the_owner_clears_a_guarded_thread(
    engine: AsyncEngine, store: MessageStore
) -> None:
    factory = make_session_factory(engine)
    commands, manager, *_ = make_commands(FakeProvider([]), store, factory)
    await store.ensure_session("cli:t", "cli")
    await store.append("cli:t", [{"role": "user", "content": "hi"}])
    await manager.set_shielded("cli:t", True)
    assert await commands.run(msg("/clear")) == "cleared this thread's history"
    assert await store.load("cli:t") == []
    assert await store.shielded("cli:t")


async def test_only_the_owner_clears_a_thread(
    engine: AsyncEngine, store: MessageStore
) -> None:
    factory = make_session_factory(engine)
    commands, *_ = make_commands(FakeProvider([]), store, factory)
    await store.ensure_session("cli:t", "cli")
    await store.append("cli:t", [{"role": "user", "content": "hi"}])
    refused = "error: only the owner can /clear a thread."
    for sender in ("peer", "system"):
        text = Message(channel="cli", sender=sender, thread_key="cli:t", text="/clear")
        assert await commands.run(text) == refused
    assert await store.load("cli:t")


async def test_prune_skips_guarded_buffers_and_says_how_many(
    engine: AsyncEngine, store: MessageStore
) -> None:
    factory = make_session_factory(engine)
    commands, manager, *_ = make_commands(FakeProvider([]), store, factory)
    for name in ("web:scratch", "web:keep", "web:keep-too"):
        await store.ensure_session(name, "web")
    for name in ("web:keep", "web:keep-too"):
        await manager.set_shielded(name, True)
    assert await commands.run(msg("/prune")) == "pruned 1 web buffer(s), kept 2 guarded"
    left = {s["thread"] for s in await store.list_sessions()}
    assert left == {"web:keep", "web:keep-too"}


async def test_only_the_owner_changes_the_default_profile(
    engine: AsyncEngine, store: MessageStore
) -> None:
    commands, manager, *_ = make_commands(
        FakeProvider([]), store, make_session_factory(engine)
    )
    stranger = replace(msg("/model-global big/model"), sender="+15550000000")
    assert (
        await commands.run(stranger) == "error: only the owner can use /model-global."
    )
    assert manager.default_model == "default-model"
