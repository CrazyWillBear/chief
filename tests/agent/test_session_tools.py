"""The `session` native tool: the agent listing/creating/deleting its threads."""

import json
from collections.abc import Callable, Mapping
from functools import partial
from pathlib import Path

import pytest
from sqlalchemy.ext.asyncio import AsyncEngine

from chief.agent.manager import SessionManager, ToolsFactory
from chief.agent.session_tools import ToolsChangedHook, register_session_tools
from chief.agent.squad_link import NoSquads
from chief.agent.tool_sets import ToolSets
from chief.approvals import Approval
from chief.audit import AuditLog
from chief.config.schema import ToolProfile
from chief.cron.service import CronService
from chief.gate import AskApproval
from chief.hooks.pretool import SessionMadeHook
from chief.persistence.session_dirs import session_dir
from chief.persistence.session_files import SETTINGS_FILE
from chief.persistence.store import MessageStore
from chief.policy import (
    DEFAULT_CHANNEL_DEFAULTS,
    RICH,
    Audience,
    StreamPolicy,
    owner_audience,
)
from chief.provider.base import ToolCall, ToolSpec
from chief.tools import Tool, ToolContext, ToolRegistry
from tests.fakes import FakeProvider, disk_settings


def make_registry(
    store: MessageStore,
    owner_handles: tuple[str, ...] = (),
    primary: tuple[str, str] | None = None,
    tools_factory: ToolsFactory = lambda thread, channel: ToolRegistry(),
    ask: AskApproval | None = None,
    audience: Audience | None = None,
    on_made: SessionMadeHook | None = None,
    squads: NoSquads | None = None,
    on_tools_changed: ToolsChangedHook | None = None,
    audit: AuditLog | None = None,
    channel_defaults: Mapping[str, StreamPolicy] = DEFAULT_CHANNEL_DEFAULTS,
    servers: Mapping[str, str] | None = None,
) -> tuple[ToolRegistry, SessionManager]:
    manager = SessionManager(
        provider=FakeProvider([]),
        tools_factory=tools_factory,
        store=store,
        default_model="default-model",
        system_prompt="s",
        max_concurrent=4,
        audience=audience,
    )
    if squads is not None:
        manager.set_squads(squads)
    registry = ToolRegistry()
    register_session_tools(
        registry,
        manager,
        owner_handles=owner_handles,
        primary=primary,
        model_aliases=frozenset({"opus"}),
        ask=ask,
        on_made=on_made,
        tool_sets=ToolSets(manager.files, servers=servers),
        audit=audit,
        on_tools_changed=on_tools_changed,
        channel_defaults=channel_defaults,
    )
    return registry, manager


def call(action: str, **args: object) -> ToolCall:
    return ToolCall(id="1", name="session", arguments={"action": action, **args})


def write_settings(thread_key: str, text: str) -> None:
    """Hand-write a thread's Settings.yaml, as the owner would."""
    path = session_dir(thread_key)
    path.mkdir(parents=True, exist_ok=True)
    (path / SETTINGS_FILE).write_text(text)


CTX = ToolContext(thread_key="cli:self", channel="cli")


async def test_list_reports_known_threads(
    engine: AsyncEngine, store: MessageStore
) -> None:
    await store.ensure_session("imessage:+1", "imessage")
    registry, _ = make_registry(store)
    result = await registry.dispatch(call("list"), context=CTX)
    assert "imessage:+1" in result
    assert "imessage" in result


async def test_list_tags_threads_that_reach_only_the_owner(
    engine: AsyncEngine, store: MessageStore
) -> None:
    """A session that must reach the owner (the forward-to-owner rule in the
    messaging skill) finds the owner's iMessage thread by this tag; a
    stranger's 1:1 on the same channel stays untagged."""
    await store.ensure_session("+15550001", "imessage")
    await store.ensure_session("+15559999", "imessage")
    await store.ensure_session("web:main", "web")
    registry, _ = make_registry(store, owner_handles=("+15550001",))
    lines = (await registry.dispatch(call("list"), context=CTX)).splitlines()
    by_thread = {line.split()[1]: line for line in lines}
    assert "(owner)" in by_thread["+15550001"]
    assert "(owner)" in by_thread["web:main"]
    assert "(owner)" not in by_thread["+15559999"]
    assert "primary" not in "".join(lines)


async def test_list_tags_the_primary_owner_thread(
    engine: AsyncEngine, store: MessageStore
) -> None:
    """With several owner threads (phone and email handles), exactly one —
    ``primary_target`` — is where a forward to the owner goes."""
    await store.ensure_session("+15550001", "imessage")
    await store.ensure_session("owner@example.com", "imessage")
    registry, _ = make_registry(
        store,
        owner_handles=("+15550001", "owner@example.com"),
        primary=("imessage", "+15550001"),
    )
    lines = (await registry.dispatch(call("list"), context=CTX)).splitlines()
    by_thread = {line.split()[1]: line for line in lines}
    assert "(owner, primary)" in by_thread["+15550001"]
    assert "primary" not in by_thread["owner@example.com"]
    assert "(owner)" in by_thread["owner@example.com"]


async def test_list_when_empty(engine: AsyncEngine, store: MessageStore) -> None:
    registry, _ = make_registry(store)
    assert await registry.dispatch(call("list"), context=CTX) == "no sessions"


async def test_create_registers_a_thread(
    engine: AsyncEngine, store: MessageStore
) -> None:
    registry, _ = make_registry(store)
    result = await registry.dispatch(
        call("create", thread_key="cli:new", channel="cli"), context=CTX
    )
    assert "cli:new" in result
    assert await store.channel("cli:new") == "cli"


async def test_create_stores_a_key_without_extra_spaces(
    engine: AsyncEngine, store: MessageStore
) -> None:
    await store.ensure_session("cli:old  job", "cli")
    registry, _ = make_registry(store)

    async def create(key: str) -> str:
        return await registry.dispatch(call("create", thread_key=key), context=CTX)

    assert await create(" cli:my  job ") == "session 'cli:my job' registered"
    assert await create("cli:my  job") == "session 'cli:my job' already exists"
    assert await create("cli:old  job") == "session 'cli:old  job' already exists"
    assert await create("  ") == "error: create needs thread_key"
    threads = {row["thread"] for row in await store.list_sessions()}
    assert threads == {"cli:my job", "cli:old  job"}


async def test_create_defaults_channel_to_context(
    engine: AsyncEngine, store: MessageStore
) -> None:
    registry, _ = make_registry(store)
    await registry.dispatch(call("create", thread_key="cli:new"), context=CTX)
    assert await store.channel("cli:new") == "cli"


async def test_create_tells_the_hooks_which_chat_made_the_new_one(
    engine: AsyncEngine, store: MessageStore
) -> None:
    made: list[tuple[str, str]] = []

    async def on_made(new: str, maker: str) -> None:
        made.append((new, maker))

    registry, _ = make_registry(store, on_made=on_made)
    await registry.dispatch(call("create", thread_key="cli:new"), context=CTX)
    await registry.dispatch(call("create", thread_key="cli:new"), context=CTX)
    assert made == [("cli:new", "cli:self")]


async def test_create_records_the_agent_that_made_the_session(
    engine: AsyncEngine, store: MessageStore
) -> None:
    registry, manager = make_registry(store)
    await registry.dispatch(call("create", thread_key="cli:new"), context=CTX)
    assert await manager.made_unasked("cli:new", CTX.thread_key)
    assert not await manager.made_unasked("cli:new", "cli:someone-else")


async def test_create_copies_the_makers_ask_rules_and_tools(
    engine: AsyncEngine, store: MessageStore
) -> None:
    registry, manager = make_registry(store)
    write_settings(
        "cli:self", "ask:\n  - web_fetch\ntools:\n  off:\n    shell: owner\n"
    )
    await registry.dispatch(call("create", thread_key="cli:new"), context=CTX)
    assert manager.files.rules("cli:new", "ask") == ("web_fetch",)
    assert ToolSets(manager.files).off("cli:new") == {"shell": "owner"}


async def test_create_copies_the_makers_tool_list(
    engine: AsyncEngine, store: MessageStore
) -> None:
    registry, manager = make_registry(store)
    write_settings(
        "cli:self", "tools:\n  set: texting\n  on: [web_fetch]\n  off: {shell: owner}\n"
    )
    await registry.dispatch(call("create", thread_key="cli:new"), context=CTX)
    assert manager.files.tools("cli:new") == {
        "set": "texting",
        "on": ["web_fetch"],
        "off": {"shell": "owner"},
    }


async def test_create_copies_each_of_the_makers_tool_lists(store: MessageStore) -> None:
    registry, manager = make_registry(store)
    write_settings("cli:self", "tools: {set: [basic, file-ops]}\n")
    await registry.dispatch(call("create", thread_key="cli:new"), context=CTX)
    assert manager.files.tools("cli:new") == {"set": ["basic", "file-ops"]}


OWNER = "+15550001"
SHARED = ToolContext(thread_key="+15559999", channel="imessage")


async def make_shared_maker(
    store: MessageStore, settings: str = ""
) -> tuple[ToolRegistry, SessionManager]:
    await store.ensure_session(SHARED.thread_key, SHARED.channel)
    write_settings(SHARED.thread_key, settings)
    audience = partial(owner_audience, owner_handles=(OWNER,))
    return make_registry(store, owner_handles=(OWNER,), audience=audience)


@pytest.mark.parametrize(
    ("key", "channel"),
    [
        ("web:new", "web"),
        ("cli:new", "cli"),
        (OWNER, "imessage"),
        ("web:new", "imessage"),
        ("cli:main", "imessage"),
        ("cli:main", "signal"),
    ],
)
async def test_a_chat_with_other_people_cannot_make_an_owner_chat(
    store: MessageStore, key: str, channel: str
) -> None:
    registry, _ = await make_shared_maker(store, "tools: {on: [session]}\n")
    result = await registry.dispatch(
        call("create", thread_key=key, channel=channel), context=SHARED
    )
    assert result.startswith(f"error: '{key}' not made: ")
    assert "other people" in result
    assert await store.channel(key) is None
    assert not session_dir(key).exists()


async def test_a_chat_with_other_people_passes_on_the_default_tool_list(
    store: MessageStore,
) -> None:
    registry, manager = await make_shared_maker(store)
    await registry.dispatch(call("create", thread_key="+15558888"), context=SHARED)
    assert await store.channel("+15558888") == "imessage"
    sets = ToolSets(manager.files)
    # The list is in the new chat's own file, so it holds however the chat is read.
    for other_people in (True, False):
        assert sets.chosen("+15558888", other_people=other_people) == ["texting"]
    assert sets.admits("+15558888", "reply", other_people=True)
    assert not sets.admits("+15558888", "shell", other_people=True)


async def test_a_chat_with_other_people_passes_on_its_named_list_and_extras(
    store: MessageStore,
) -> None:
    block = {"set": "research", "on": ["session"]}
    registry, manager = await make_shared_maker(
        store, "tools: {set: research, on: [session]}\n"
    )
    await registry.dispatch(call("create", thread_key="+15558888"), context=SHARED)
    assert manager.files.tools("+15558888") == block


async def make_owner_maker(
    store: MessageStore, settings: str
) -> tuple[ToolRegistry, SessionManager]:
    await store.ensure_session(OWNER, "imessage")
    write_settings(OWNER, settings)
    audience = partial(owner_audience, owner_handles=(OWNER,))
    return make_registry(store, owner_handles=(OWNER,), audience=audience)


async def test_a_named_chat_made_from_the_owners_texts_is_a_web_chat(
    store: MessageStore,
) -> None:
    registry, manager = await make_owner_maker(store, "")
    maker = ToolContext(OWNER, "imessage")
    await registry.dispatch(call("create", thread_key="research"), context=maker)
    assert await store.channel("research") == "web"
    assert ToolSets(manager.files).chosen("research", other_people=False) == ["full"]


@pytest.mark.parametrize(
    "key", ["+15558888", "someone@example.com", "0123456789abcdef" * 2]
)
async def test_an_address_made_from_the_owners_texts_stays_on_imessage(
    store: MessageStore, key: str
) -> None:
    registry, _ = await make_owner_maker(store, "")
    maker = ToolContext(OWNER, "imessage")
    await registry.dispatch(call("create", thread_key=key), context=maker)
    assert await store.channel(key) == "imessage"


async def test_a_named_channel_wins_over_the_default_one(store: MessageStore) -> None:
    registry, _ = await make_owner_maker(store, "")
    maker = ToolContext(OWNER, "imessage")
    await registry.dispatch(
        call("create", thread_key="research", channel="imessage"), context=maker
    )
    assert await store.channel("research") == "imessage"


@pytest.mark.parametrize(
    "key", ["+15558888", "someone@example.com", "0123456789abcdef" * 2]
)
@pytest.mark.parametrize("channel", ["web", "cli", None])
async def test_a_key_that_names_a_person_gets_no_chat_on_the_owners_channels(
    store: MessageStore, key: str, channel: str | None
) -> None:
    await store.ensure_session("web:agent", "web")
    registry, _ = await make_owner_maker(store, "")
    maker = ToolContext("web:agent", "web")  # what a chat takes when none is named
    named = {} if channel is None else {"channel": channel}
    refused = await registry.dispatch(
        call("create", thread_key=key, **named), context=maker
    )
    assert refused.startswith("error: ") and "channel" in refused
    assert await store.channel(key) is None
    made = await registry.dispatch(
        call("create", thread_key=key, channel="imessage"), context=maker
    )
    assert "registered" in made and await store.channel(key) == "imessage"


@pytest.mark.parametrize("channel", ["web", "cli", "imessage"])
async def test_the_owners_own_handle_may_have_a_chat_on_any_channel(
    store: MessageStore, channel: str
) -> None:
    await store.ensure_session("web:agent", "web")
    audience = partial(owner_audience, owner_handles=(OWNER,))
    registry, manager = make_registry(store, owner_handles=(OWNER,), audience=audience)
    made = await registry.dispatch(
        call("create", thread_key=OWNER, channel=channel),
        context=ToolContext("web:agent", "web"),
    )
    assert "registered" in made
    assert manager.owner_only(channel, OWNER)


async def test_a_partial_policy_on_a_known_thread_fills_from_its_own_channel(
    store: MessageStore,
) -> None:
    await store.ensure_session("research", "imessage")
    registry, _ = await make_owner_maker(store, "")
    await registry.dispatch(
        call("create", thread_key="research", policy={"tools": True}),
        context=ToolContext(OWNER, "imessage"),
    )
    base = DEFAULT_CHANNEL_DEFAULTS["imessage"]
    expected = StreamPolicy.from_dict({"tools": True}, base).to_dict()
    assert await store.stream_policy("research") == expected


@pytest.mark.parametrize(
    "block",
    [
        "{set: developer, on: [web_fetch], off: {x: owner}}",
        "{set: full, on: [web_fetch], off: {x: owner}}",
        "{set: [basic, file-ops], on: [web_fetch], off: {x: owner}}",
        "{on: [shell], off: {x: owner}}",
    ],
    ids=["developer", "full", "several", "no-list"],
)
async def test_an_owner_chat_makes_a_chat_with_other_people_on_texting_alone(
    store: MessageStore, block: str
) -> None:
    registry, manager = await make_owner_maker(
        store,
        f"tools: {block}\nask: [send_msg]\n"
        "mcp: {hidden: ['fs_*'], shown: ['db_*']}\n",
    )
    maker = ToolContext(OWNER, "imessage")
    await registry.dispatch(call("create", thread_key="+15558888"), context=maker)
    assert disk_settings("+15558888") == {
        "tools": {"set": ["texting"], "off": {"x": "owner"}},
        "ask": ["send_msg"],
        "mcp": {"hidden": ["fs_*"]},
    }


@pytest.mark.parametrize(
    ("block", "copied"),
    [
        (
            "{set: developer, on: [web_fetch], off: {x: owner}}",
            {"set": "developer", "on": ["web_fetch"], "off": {"x": "owner"}},
        ),
        ("{on: [shell]}", None),
        ("{on: [shell], off: {x: owner}}", {"off": {"x": "owner"}}),
    ],
    ids=["named-list", "unused-extras", "unused-extras-and-off"],
)
async def test_an_owner_chat_passes_its_tools_on_to_an_owner_chat(
    store: MessageStore, block: str, copied: dict[str, object] | None
) -> None:
    registry, manager = await make_owner_maker(store, f"tools: {block}\n")
    await registry.dispatch(
        call("create", thread_key="web:new", channel="web"),
        context=ToolContext(OWNER, "imessage"),
    )
    assert await manager.channel("web:new") == "web"
    assert manager.files.tools("web:new") == copied


async def test_a_chat_with_other_people_passes_on_extras_to_its_default_list(
    store: MessageStore,
) -> None:
    registry, manager = await make_shared_maker(store, "tools: {on: [shell]}\n")
    await registry.dispatch(call("create", thread_key="+15558888"), context=SHARED)
    assert manager.files.tools("+15558888") == {"set": ["texting"], "on": ["shell"]}


async def test_create_copies_the_makers_hidden_mcp_tools(
    engine: AsyncEngine, store: MessageStore
) -> None:
    registry, manager = make_registry(store)
    write_settings(
        "cli:self", "mcp:\n  hidden:\n    - 'fs_*'\n  shown:\n    - 'db_*'\n"
    )
    await registry.dispatch(call("create", thread_key="cli:new"), context=CTX)
    assert manager.files.mcp("cli:new", "hidden") == ("fs_*",)
    assert manager.files.mcp("cli:new", "shown") == ()


async def test_create_is_refused_when_a_limit_key_is_empty_in_the_makers_file(
    engine: AsyncEngine, store: MessageStore
) -> None:
    registry, manager = make_registry(store)
    write_settings("cli:self", "ask:\n")
    result = await registry.dispatch(call("create", thread_key="cli:new"), context=CTX)
    assert result.startswith("error:") and "cli:self" in result
    assert "fix the file" in result
    assert await manager.channel("cli:new") is None


async def test_create_is_refused_when_the_makers_limits_cannot_be_copied(
    engine: AsyncEngine, store: MessageStore
) -> None:
    registry, manager = make_registry(store)
    write_settings("cli:self", "ask: [\n")
    result = await registry.dispatch(call("create", thread_key="cli:new"), context=CTX)
    assert result.startswith("error:")
    assert await manager.channel("cli:new") is None


async def test_create_with_policy_persists_a_normalized_override(
    engine: AsyncEngine, store: MessageStore
) -> None:
    """AC4: a `policy` arg on create stores the full normalized policy dict."""
    registry, _ = make_registry(store)
    await registry.dispatch(
        call(
            "create",
            thread_key="cli:new",
            policy={"deltas": True, "tools": True, "results": "inline"},
        ),
        context=CTX,
    )
    assert await store.stream_policy("cli:new") == {
        "deltas": True,
        "tools": True,
        "results": "inline",
        "send_guard": False,
    }


async def test_create_on_existing_thread_reports_unchanged(
    engine: AsyncEngine, store: MessageStore
) -> None:
    """Re-creating a known thread without a policy is honest about the no-op."""
    await store.ensure_session("cli:new", "cli")
    registry, _ = make_registry(store)
    result = await registry.dispatch(call("create", thread_key="cli:new"), context=CTX)
    assert "already exists" in result
    assert "registered" not in result


async def test_create_with_policy_on_existing_thread_updates_override(
    engine: AsyncEngine, store: MessageStore
) -> None:
    """A policy on an already-existing thread is applied, not silently dropped."""
    await store.ensure_session("cli:new", "cli")
    registry, _ = make_registry(store)
    result = await registry.dispatch(
        call(
            "create",
            thread_key="cli:new",
            policy={"deltas": True, "tools": True, "results": "inline"},
        ),
        context=CTX,
    )
    assert "already exists" in result
    assert await store.stream_policy("cli:new") == {
        "deltas": True,
        "tools": True,
        "results": "inline",
        "send_guard": False,
    }


async def test_a_partial_policy_fills_from_the_channel_default(
    engine: AsyncEngine, store: MessageStore
) -> None:
    registry, _ = make_registry(store, channel_defaults={"cli": RICH})
    await registry.dispatch(
        call("create", thread_key="cli:new", policy={"tools": False}), context=CTX
    )
    assert await store.stream_policy("cli:new") == {**RICH.to_dict(), "tools": False}


async def test_a_partial_policy_on_an_existing_thread_fills_from_its_override(
    engine: AsyncEngine, store: MessageStore
) -> None:
    await store.ensure_session("cli:new", "cli", {"results": "inline"})
    registry, _ = make_registry(store, channel_defaults={"cli": RICH})
    await registry.dispatch(
        call("create", thread_key="cli:new", policy={"tools": True}), context=CTX
    )
    assert await store.stream_policy("cli:new") == {
        "deltas": False,
        "tools": True,
        "results": "inline",
        "send_guard": False,
    }


async def test_a_policy_that_saves_nothing_is_reported_not_claimed(
    engine: AsyncEngine, store: MessageStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    await store.ensure_session("cli:new", "cli")

    async def saves_nothing(thread_key: str, policy: object) -> None:
        return None

    monkeypatch.setattr(store, "set_stream_policy", saves_nothing)
    registry, _ = make_registry(store)
    result = await registry.dispatch(
        call("create", thread_key="cli:new", policy={"tools": True}), context=CTX
    )
    assert result.startswith("error:")
    assert "updated" not in result


async def test_create_with_a_bad_policy_errors_and_creates_no_override(
    engine: AsyncEngine, store: MessageStore
) -> None:
    registry, _ = make_registry(store)
    result = await registry.dispatch(
        call("create", thread_key="cli:new", policy={"results": "nope"}),
        context=CTX,
    )
    assert result.startswith("error: invalid stream policy")
    assert await store.channel("cli:new") is None  # no row created


async def test_create_seeds_a_new_threads_model_and_effort(
    engine: AsyncEngine, store: MessageStore
) -> None:
    """A lead starts a manager thread already on its model and effort."""
    registry, _ = make_registry(store)
    result = await registry.dispatch(
        call("create", thread_key="cli:new", model="opus", effort="high"),
        context=CTX,
    )
    assert "registered" in result
    assert disk_settings("cli:new").get("model") == "opus"
    assert disk_settings("cli:new").get("effort") == "high"


async def test_create_refuses_model_or_effort_on_an_existing_thread(
    engine: AsyncEngine, store: MessageStore
) -> None:
    """Seed-only: an existing thread changes model via its own `switch_model`."""
    await store.ensure_session("cli:other", "cli")
    await store.ensure_session("cli:self", "cli")
    registry, manager = make_registry(store)
    session = await manager.get_or_create("cli:other", "cli")
    for key in ("cli:other", "cli:self"):  # another thread, and your own
        for kwargs in ({"model": "opus"}, {"effort": "high"}):
            result = await registry.dispatch(
                call("create", thread_key=key, **kwargs), context=CTX
            )
            assert result.startswith("error:") and "switch_model" in result
    assert (session.model, session.effort) != ("opus", "high")
    assert disk_settings("cli:other").get("model") is None


async def test_create_with_an_unknown_model_errors_and_writes_nothing(
    engine: AsyncEngine, store: MessageStore
) -> None:
    """Same check as `switch_model`, made before anything is written."""
    registry, _ = make_registry(store)
    result = await registry.dispatch(
        call("create", thread_key="cli:new", model="sonnet", effort="high"),
        context=CTX,
    )
    assert result.startswith("error:")
    assert "opus" in result  # names the known models
    assert await store.channel("cli:new") is None  # no row created


async def test_create_seeds_nothing_when_the_row_appeared_after_the_check(
    engine: AsyncEngine, store: MessageStore
) -> None:
    """A row created between the existence check and create isn't re-modelled."""
    await store.ensure_session("cli:other", "cli")
    registry, manager = make_registry(store)

    async def no_row(thread_key: str) -> None:  # the check ran before the row
        return None

    manager.channel = no_row  # type: ignore[method-assign]
    result = await registry.dispatch(
        call("create", thread_key="cli:other", model="opus"), context=CTX
    )
    assert result.startswith("error:")
    assert disk_settings("cli:other").get("model") is None


async def test_create_builds_a_new_threads_session_on_its_own_channel(
    engine: AsyncEngine, store: MessageStore
) -> None:
    """Seeding from another channel must not gate the new thread there."""
    channels: list[str] = []

    def tools_factory(thread: str, channel: str) -> ToolRegistry:
        channels.append(channel)
        return ToolRegistry()

    registry, _ = make_registry(store, tools_factory=tools_factory)
    await registry.dispatch(
        call("create", thread_key="swarm:x", channel="web", model="opus"),
        context=CTX,
    )
    assert channels == ["web"]


async def test_a_chats_tools_are_built_for_its_stored_channel(
    store: MessageStore,
) -> None:
    channels: list[str] = []

    def tools_factory(thread: str, channel: str) -> ToolRegistry:
        channels.append(channel)
        return ToolRegistry()

    await store.ensure_session("cli:main", "imessage")
    _, manager = make_registry(store, tools_factory=tools_factory)
    await manager.get_or_create("cli:main", "cli")
    assert channels == ["imessage"]


async def test_delete_removes_a_thread(
    engine: AsyncEngine, store: MessageStore
) -> None:
    await store.ensure_session("cli:other", "cli")
    registry, _ = make_registry(store)
    result = await registry.dispatch(
        call("delete", thread_key="cli:other"), context=CTX
    )
    assert "cli:other" in result
    assert await store.channel("cli:other") is None


async def test_delete_names_the_schedules_it_ended(
    engine: AsyncEngine, store: MessageStore, cron: CronService
) -> None:
    await store.ensure_session("cli:other", "cli")
    wake = await cron.create(
        description="brief",
        spec="@every 60",
        wake_channel="cli",
        wake_thread="cli:other",
        prompt="p",
    )
    registry, _ = make_registry(store)
    result = await registry.dispatch(
        call("delete", thread_key="cli:other"), context=CTX
    )
    assert result == (
        "session 'cli:other' deleted\n"
        "cli:other's schedules that ended:\n"
        f"#{wake} [@every 60] brief -> wakes cli:other"
    )


async def test_delete_with_keep_commands_keeps_the_command(
    engine: AsyncEngine, store: MessageStore, cron: CronService
) -> None:
    await store.ensure_session("cli:other", "cli")
    wake = await cron.create(
        description="brief",
        spec="@every 60",
        wake_channel="cli",
        wake_thread="cli:other",
        prompt="p",
    )
    command = await cron.create(
        description="backup",
        spec="@every 60",
        wake_channel="cli",
        wake_thread="cli:other",
        command="ls",
    )
    registry, _ = make_registry(store)
    result = await registry.dispatch(
        call("delete", thread_key="cli:other", keep_commands=True), context=CTX
    )
    assert result == (
        "session 'cli:other' deleted\n"
        "cli:other's schedules that ended:\n"
        f"#{wake} [@every 60] brief -> wakes cli:other"
    )
    assert [row.id for row in await cron.list_enabled()] == [command]


async def test_delete_keeps_commands_only_for_a_true_flag(
    engine: AsyncEngine, store: MessageStore, cron: CronService
) -> None:
    await store.ensure_session("cli:other", "cli")
    await cron.create(
        description="backup",
        spec="@every 60",
        wake_channel="cli",
        wake_thread="cli:other",
        command="ls",
    )
    registry, _ = make_registry(store)
    await registry.dispatch(
        call("delete", thread_key="cli:other", keep_commands="false"), context=CTX
    )
    assert await cron.list_enabled() == []


async def test_clear_wipes_transcript_keeps_row(
    engine: AsyncEngine, store: MessageStore
) -> None:
    await store.ensure_session("cli:other", "cli")
    await store.append("cli:other", [{"role": "user", "content": "hi"}])
    registry, _ = make_registry(store)
    await registry.dispatch(call("clear", thread_key="cli:other"), context=CTX)
    assert await store.load("cli:other") == []
    assert await store.channel("cli:other") == "cli"


async def test_the_session_tool_cannot_write_a_gate_rule_list(
    engine: AsyncEngine, store: MessageStore
) -> None:
    # Rules change only through the gate's own card answers, never the model's tool.
    await store.ensure_session("cli:other", "cli")
    registry, _ = make_registry(store)
    result = await registry.dispatch(
        call("allow", thread_key="cli:other", rules=["shell: rm"]), context=CTX
    )
    assert result.startswith("error")
    assert disk_settings("cli:other") == {}


async def test_delete_own_thread_refused(
    engine: AsyncEngine, store: MessageStore
) -> None:
    await store.ensure_session("cli:self", "cli")
    registry, _ = make_registry(store)
    result = await registry.dispatch(call("delete", thread_key="cli:self"), context=CTX)
    assert result.startswith("error")
    assert await store.channel("cli:self") == "cli"


async def test_clear_own_thread_refused(
    engine: AsyncEngine, store: MessageStore
) -> None:
    await store.ensure_session("cli:self", "cli")
    await store.append("cli:self", [{"role": "user", "content": "hi"}])
    registry, _ = make_registry(store)
    result = await registry.dispatch(call("clear", thread_key="cli:self"), context=CTX)
    assert result.startswith("error")
    assert await store.load("cli:self") == [{"role": "user", "content": "hi"}]


async def test_delete_busy_other_thread_refused(
    engine: AsyncEngine, store: MessageStore
) -> None:
    await store.ensure_session("cli:busy", "cli")
    await store.append("cli:busy", [{"role": "user", "content": "hi"}])
    registry, manager = make_registry(store)
    session = await manager.get_or_create("cli:busy", "cli")
    async with session.lock:  # a turn holds this lock for its whole duration
        result = await registry.dispatch(
            call("delete", thread_key="cli:busy"), context=CTX
        )
    assert result.startswith("error")
    assert await store.channel("cli:busy") == "cli"
    assert await store.load("cli:busy") == [{"role": "user", "content": "hi"}]


async def test_clear_busy_other_thread_refused(
    engine: AsyncEngine, store: MessageStore
) -> None:
    await store.ensure_session("cli:busy", "cli")
    await store.append("cli:busy", [{"role": "user", "content": "hi"}])
    registry, manager = make_registry(store)
    session = await manager.get_or_create("cli:busy", "cli")
    async with session.lock:  # a turn holds this lock for its whole duration
        result = await registry.dispatch(
            call("clear", thread_key="cli:busy"), context=CTX
        )
    assert result.startswith("error")
    assert await store.load("cli:busy") == [{"role": "user", "content": "hi"}]


async def test_delete_requires_thread_key(
    engine: AsyncEngine, store: MessageStore
) -> None:
    registry, _ = make_registry(store)
    result = await registry.dispatch(call("delete"), context=CTX)
    assert result.startswith("error")


@pytest.mark.parametrize("name", ["schedules", "shown"])
async def test_a_delete_takes_no_shown_schedules_from_the_model(
    engine: AsyncEngine, store: MessageStore, name: str
) -> None:
    await store.ensure_session("cli:other", "cli")
    registry, manager = make_registry(store)
    given = call("delete", thread_key="cli:other", **{name: ["1"]})
    result = await registry.dispatch(given, context=CTX)
    assert result.startswith("error: bad arguments")
    assert await manager.channel("cli:other") == "cli"


async def test_unknown_action_errors(engine: AsyncEngine, store: MessageStore) -> None:
    registry, _ = make_registry(store)
    result = await registry.dispatch(call("frobnicate"), context=CTX)
    assert result.startswith("error")


async def test_mcp_sets_this_threads_opt_in_globs_live_and_persisted(
    engine: AsyncEngine, store: MessageStore
) -> None:
    registry, manager = make_registry(store, ask=_Card(Approval.ONCE))
    await store.ensure_session("cli:self", "cli")
    result = await registry.dispatch(call("mcp", mcp=["mcp_big_*"]), context=CTX)
    assert "mcp_big_*" in result
    assert manager.mcp.shown("cli:self") == ("mcp_big_*",)
    assert disk_settings("cli:self") == {"mcp": {"shown": ["mcp_big_*"]}}


async def test_showing_mcp_tools_in_another_session_needs_a_card(
    engine: AsyncEngine, store: MessageStore
) -> None:
    card = _Card(Approval.ONCE)
    registry, manager = make_registry(store, ask=card)
    await store.ensure_session("cli:other", "cli")
    result = await registry.dispatch(
        call("mcp", thread_key="cli:other", mcp=["mcp_big_*"]), context=CTX
    )
    assert "mcp_big_*" in result
    assert manager.mcp.shown("cli:other") == ("mcp_big_*",)
    [(asker, question)] = card.questions
    assert asker == "cli:self" and '"cli:other"' in question
    assert "showing MCP tools" in question


async def test_showing_in_another_session_is_refused_when_the_card_is_denied(
    engine: AsyncEngine, store: MessageStore
) -> None:
    registry, manager = make_registry(store, ask=_Card(Approval.DENY))
    await store.ensure_session("cli:other", "cli")
    result = await registry.dispatch(
        call("mcp", thread_key="cli:other", mcp=["mcp_big_*"]), context=CTX
    )
    assert result == "show list not changed: it was not approved"
    assert manager.mcp.shown("cli:other") == ()
    assert disk_settings("cli:other") == {}


async def test_showing_in_another_session_is_refused_with_no_card_path(
    engine: AsyncEngine, store: MessageStore
) -> None:
    registry, manager = make_registry(store)
    await store.ensure_session("cli:other", "cli")
    result = await registry.dispatch(
        call("mcp", thread_key="cli:other", mcp=["mcp_big_*"]), context=CTX
    )
    assert "not approved" in result
    assert manager.mcp.shown("cli:other") == ()


async def test_a_stranger_showing_in_another_session_also_needs_the_card(
    engine: AsyncEngine, store: MessageStore
) -> None:
    card = _Card(Approval.DENY)
    registry, manager = make_registry(store, ask=card)
    await store.ensure_session("cli:other", "cli")
    stranger = ToolContext(thread_key="imessage:+15550001", channel="imessage")
    result = await registry.dispatch(
        call("mcp", thread_key="cli:other", mcp=["mcp_big_*"]), context=stranger
    )
    assert "not approved" in result
    assert manager.mcp.shown("cli:other") == ()
    assert len(card.questions) == 1


async def test_showing_in_its_own_session_needs_a_card_too(
    engine: AsyncEngine, store: MessageStore
) -> None:
    card = _Card(Approval.DENY)
    registry, manager = make_registry(store, ask=card)
    await store.ensure_session("cli:self", "cli")
    result = await registry.dispatch(call("mcp", mcp=["mcp_big_*"]), context=CTX)
    assert result == "show list not changed: it was not approved"
    assert manager.mcp.shown("cli:self") == ()
    assert len(card.questions) == 1


async def test_showing_gives_no_tool_the_chat_is_without_and_says_so(
    engine: AsyncEngine, store: MessageStore
) -> None:
    registry, manager = make_registry(store, ask=_Card(Approval.ONCE))
    manager.mcp.opt_in.update({"mcp_big_read", "mcp_big_send"})
    await store.ensure_session("cli:self", "cli")
    write_settings("cli:self", "tools: {off: {mcp_big_send: owner}}\n")
    said = await registry.dispatch(call("mcp", mcp=["mcp_big_*"]), context=CTX)
    assert "still not offered" in said and "leave them out: mcp_big_send)" in said


async def test_showing_an_unchanged_list_in_another_session_raises_no_card(
    engine: AsyncEngine, store: MessageStore
) -> None:
    card = _Card(Approval.ONCE)
    registry, _ = make_registry(store, ask=card)
    await store.ensure_session("cli:other", "cli")
    await registry.dispatch(call("mcp", thread_key="cli:other", mcp=[]), context=CTX)
    assert card.questions == []


async def test_mcp_without_a_list_reports_the_threads_globs(
    engine: AsyncEngine, store: MessageStore
) -> None:
    registry, _ = make_registry(store, ask=_Card(Approval.ONCE))
    await store.ensure_session("cli:self", "cli")
    assert "none" in await registry.dispatch(call("mcp"), context=CTX)
    await registry.dispatch(call("mcp", mcp=["mcp_big_*"]), context=CTX)
    assert "mcp_big_*" in await registry.dispatch(call("mcp"), context=CTX)


async def test_mcp_refuses_an_unknown_thread_and_bad_globs(
    engine: AsyncEngine, store: MessageStore
) -> None:
    registry, _ = make_registry(store)
    unknown = await registry.dispatch(
        call("mcp", thread_key="cli:nope", mcp=["x"]), context=CTX
    )
    assert unknown.startswith("error:")
    await store.ensure_session("cli:self", "cli")
    bad = await registry.dispatch(call("mcp", mcp=["ok", 3]), context=CTX)
    assert bad.startswith("error:")


async def test_mcp_refuses_a_bare_string_and_strips_padded_globs(
    engine: AsyncEngine, store: MessageStore
) -> None:
    """A string would iterate into one-char globs, `*` among them."""
    registry, manager = make_registry(store, ask=_Card(Approval.ONCE))
    await store.ensure_session("cli:self", "cli")
    bare = await registry.dispatch(call("mcp", mcp="mcp_big_*"), context=CTX)
    assert bare.startswith("error:")
    assert manager.mcp.shown("cli:self") == ()
    await registry.dispatch(call("mcp", mcp=[" mcp_big_* "]), context=CTX)
    assert manager.mcp.shown("cli:self") == ("mcp_big_*",)


async def test_mcp_flags_a_glob_matching_no_opt_in_tool(
    engine: AsyncEngine, store: MessageStore
) -> None:
    """A short name (`search`, not `mcp_big_search`) is the likely mistake."""
    registry, manager = make_registry(store, ask=_Card(Approval.ONCE))
    manager.mcp.opt_in.add("mcp_big_search")
    await store.ensure_session("cli:self", "cli")
    result = await registry.dispatch(
        call("mcp", mcp=["mcp_big_*", "search"]), context=CTX
    )
    assert "matches no opt-in tool: search" in result
    assert "mcp_big_*" not in result.split("matches no")[1]


async def test_stored_globs_reload_into_a_fresh_manager(
    engine: AsyncEngine, store: MessageStore
) -> None:
    """They survive a restart: a new manager reads them off the file."""
    await store.ensure_session("cli:t", "cli")
    write_settings("cli:t", "mcp:\n  shown: [mcp_big_*]\n")
    _, manager = make_registry(store)
    await manager.get_or_create("cli:t", "cli")
    assert manager.mcp.shown("cli:t") == ("mcp_big_*",)


class _Card:
    """A fake approval card that records each question and gives one answer."""

    def __init__(self, answer: Approval) -> None:
        self.answer = answer
        self.questions: list[tuple[str, str]] = []

    async def __call__(
        self, context: ToolContext, question: Callable[[int], str], call: str
    ) -> Approval:
        self.questions.append((context.thread_key, question(1)))
        return self.answer


async def test_mcp_hide_sets_globs_after_an_approval_card(
    engine: AsyncEngine, store: MessageStore
) -> None:
    card = _Card(Approval.ONCE)
    registry, manager = make_registry(store, ask=card)
    await store.ensure_session("cli:self", "cli")
    result = await registry.dispatch(call("mcp_hide", mcp=[" mcp_exa_* "]), context=CTX)
    assert "hidden MCP tools: mcp_exa_*" in result
    assert manager.mcp.hidden("cli:self") == ("mcp_exa_*",)
    assert disk_settings("cli:self") == {"mcp": {"hidden": ["mcp_exa_*"]}}
    assert manager.mcp.shown("cli:self") == ()  # opt-in list untouched
    [(thread, question)] = card.questions
    assert thread == "cli:self"
    assert '"cli:self"' in question and '["mcp_exa_*"]' in question


async def test_mcp_hide_change_is_refused_when_the_card_is_denied(
    engine: AsyncEngine, store: MessageStore
) -> None:
    card = _Card(Approval.DENY)
    registry, manager = make_registry(store, ask=card)
    await store.ensure_session("cli:self", "cli")
    result = await registry.dispatch(call("mcp_hide", mcp=["mcp_exa_*"]), context=CTX)
    assert result == "hide list not changed: it was not approved"
    assert manager.mcp.hidden("cli:self") == ()
    assert disk_settings("cli:self") == {}


async def test_mcp_hide_change_is_refused_with_no_card_path(
    engine: AsyncEngine, store: MessageStore
) -> None:
    """No asker wired must not read as permission."""
    registry, manager = make_registry(store)
    await store.ensure_session("cli:self", "cli")
    result = await registry.dispatch(call("mcp_hide", mcp=["mcp_exa_*"]), context=CTX)
    assert "not approved" in result
    assert manager.mcp.hidden("cli:self") == ()


async def test_mcp_hide_clears_another_thread_with_a_card(
    engine: AsyncEngine, store: MessageStore
) -> None:
    card = _Card(Approval.ONCE)  # nothing to persist: just this one yes
    registry, manager = make_registry(store, ask=card)
    await store.ensure_session("cli:other", "cli")
    await registry.dispatch(
        call("mcp_hide", thread_key="cli:other", mcp=["mcp_exa_*"]), context=CTX
    )
    await registry.dispatch(
        call("mcp_hide", thread_key="cli:other", mcp=[]), context=CTX
    )
    assert manager.mcp.hidden("cli:other") == ()
    assert disk_settings("cli:other") == {}
    assert len(card.questions) == 2


async def test_mcp_hide_report_needs_no_card(
    engine: AsyncEngine, store: MessageStore
) -> None:
    card = _Card(Approval.ONCE)
    registry, _ = make_registry(store, ask=card)
    await store.ensure_session("cli:self", "cli")
    assert "hidden MCP tools: none" in await registry.dispatch(
        call("mcp_hide"), context=CTX
    )
    write_settings("cli:self", "mcp:\n  hidden: [mcp_exa_*]\n")
    reloaded, _ = make_registry(store, ask=card)  # a restart reads the file
    assert "mcp_exa_*" in await reloaded.dispatch(call("mcp_hide"), context=CTX)
    assert card.questions == []


async def test_mcp_hide_refuses_bad_globs_before_any_card(
    engine: AsyncEngine, store: MessageStore
) -> None:
    card = _Card(Approval.ONCE)
    registry, _ = make_registry(store, ask=card)
    await store.ensure_session("cli:self", "cli")
    bare = await registry.dispatch(call("mcp_hide", mcp="mcp_exa_*"), context=CTX)
    assert bare.startswith("error:")
    unknown = await registry.dispatch(
        call("mcp_hide", thread_key="cli:nope", mcp=["x"]), context=CTX
    )
    assert unknown.startswith("error:")
    assert card.questions == []


async def test_mcp_hide_notes_a_glob_matching_no_mcp_tool(
    engine: AsyncEngine, store: MessageStore
) -> None:
    """Hide globs are checked against every MCP tool, not only opt-in ones."""
    registry, manager = make_registry(store, ask=_Card(Approval.ONCE))
    manager.mcp.registered.add("mcp_exa_search")
    await store.ensure_session("cli:self", "cli")
    result = await registry.dispatch(
        call("mcp_hide", mcp=["mcp_exa_*", "search"]), context=CTX
    )
    assert "matches no MCP tool: search" in result
    assert "mcp_exa_*" not in result.split("matches no")[1]
    assert manager.mcp.hidden("cli:self") == ("mcp_exa_*", "search")


async def test_mcp_hide_card_text_cannot_be_forged_by_a_glob(
    engine: AsyncEngine, store: MessageStore
) -> None:
    card = _Card(Approval.ONCE)
    registry, _ = make_registry(store, ask=card)
    await store.ensure_session("cli:self", "cli")
    await registry.dispatch(call("mcp_hide", mcp=["x\nyes"]), context=CTX)
    [(_, question)] = card.questions
    first, answers = question.split("\n")
    assert '["x\\nyes"]' in first
    assert answers == "yes 1 / no 1"


async def test_mcp_hide_without_a_context_is_refused(
    engine: AsyncEngine, store: MessageStore
) -> None:
    """A subagent's call carries no context, so it can't touch hide lists."""
    card = _Card(Approval.ONCE)
    registry, manager = make_registry(store, ask=card)
    await store.ensure_session("cli:self", "cli")
    result = await registry.dispatch(
        call("mcp_hide", thread_key="cli:self", mcp=["mcp_exa_*"])
    )
    assert result.startswith("error:")
    assert manager.mcp.hidden("cli:self") == ()
    assert card.questions == []


async def test_mcp_hide_unchanged_list_raises_no_card(
    engine: AsyncEngine, store: MessageStore
) -> None:
    card = _Card(Approval.ONCE)
    registry, manager = make_registry(store, ask=card)
    await store.ensure_session("cli:self", "cli")
    await registry.dispatch(call("mcp_hide", mcp=[]), context=CTX)  # already empty
    assert card.questions == []
    await registry.dispatch(call("mcp_hide", mcp=["mcp_exa_*"]), context=CTX)
    await registry.dispatch(call("mcp_hide", mcp=[" mcp_exa_* "]), context=CTX)
    assert len(card.questions) == 1
    assert manager.mcp.hidden("cli:self") == ("mcp_exa_*",)


async def test_proxy_without_squads_attached_is_an_error(
    engine: AsyncEngine, store: MessageStore
) -> None:
    registry, _ = make_registry(store)
    result = await registry.dispatch(call("proxy", proxy="on"), context=CTX)
    assert result.startswith("error:")


class _Leads(NoSquads):
    """A squad link where each member maps to its leader; nothing else is squadded.

    ``refused`` lists the (caller, target) pairs whose reach the squads refuse.
    """

    def __init__(
        self, leaders: dict[str, str], refused: frozenset[tuple[str, str]] = frozenset()
    ) -> None:
        self._leaders = leaders
        self._refused = refused

    async def leaders(self) -> dict[str, str]:
        return dict(self._leaders)

    async def reach_problem(
        self, caller: str, target: str, *, wipes: bool = False
    ) -> str | None:
        return "refused" if (caller, target) in self._refused else None


class _WipeRefusing(_Leads):
    """Refuses every wipe, as the squads refuse one of a squad's sessions."""

    async def reach_problem(
        self, caller: str, target: str, *, wipes: bool = False
    ) -> str | None:
        return "wipe refused" if wipes else None


class _Notes:
    """Records the notes a change hands its session."""

    def __init__(self) -> None:
        self.told: list[tuple[str, str, str]] = []

    async def tell(self, hearer: str, by: str, body: str) -> None:
        self.told.append((hearer, by, body))


async def _ran(**_: object) -> str:
    return "ran"


def _with_tools(registry: ToolRegistry, *names: str) -> None:
    for name in names:
        spec = ToolSpec(name=name, description=".", parameters={})
        registry.register(Tool(spec=spec, handler=_ran))


async def test_a_leader_takes_a_tool_off_its_member_until_given_back(
    engine: AsyncEngine, store: MessageStore, tmp_path: Path
) -> None:
    registry, manager = make_registry(
        store,
        squads=_Leads({"cli:member": "cli:self"}),
        audit=AuditLog(tmp_path / "audit.jsonl"),
    )
    _with_tools(registry, "shell")
    await store.ensure_session("cli:member", "cli")
    taken = await registry.dispatch(
        call("tools", thread_key="cli:member", take=["shell"]), context=CTX
    )
    assert "took shell" in taken
    assert ToolSets(manager.files).off("cli:member") == {"shell": "cli:self"}
    assert "session_tools" in (tmp_path / "audit.jsonl").read_text()
    given = await registry.dispatch(
        call("tools", thread_key="cli:member", give_back=["shell"]), context=CTX
    )
    assert "gave back shell" in given
    assert ToolSets(manager.files).off("cli:member") == {}


async def test_a_tool_the_owner_switched_off_stays_off_to_the_leader(
    engine: AsyncEngine, store: MessageStore, tmp_path: Path
) -> None:
    registry, manager = make_registry(store, squads=_Leads({"cli:member": "cli:self"}))
    _with_tools(registry, "shell")
    await store.ensure_session("cli:member", "cli")
    ToolSets(manager.files).set_off("cli:member", {"shell": "owner"})
    result = await registry.dispatch(
        call("tools", thread_key="cli:member", give_back=["shell"]), context=CTX
    )
    assert "not yours to give back" in result
    assert ToolSets(manager.files).off("cli:member") == {"shell": "owner"}


async def test_a_session_named_owner_cannot_change_tools(
    engine: AsyncEngine, store: MessageStore
) -> None:
    registry, manager = make_registry(store)
    _with_tools(registry, "shell")
    await store.ensure_session("cli:member", "cli")
    await manager.set_made_by("cli:member", "owner")
    result = await registry.dispatch(
        call("tools", thread_key="cli:member", take=["shell"]),
        context=ToolContext(thread_key="owner", channel="cli"),
    )
    assert "no session can act as it" in result
    assert ToolSets(manager.files).off("cli:member") == {}


async def test_a_session_that_made_a_thread_may_take_a_tool_from_it(
    engine: AsyncEngine, store: MessageStore
) -> None:
    registry, manager = make_registry(store)
    _with_tools(registry, "shell")
    await store.ensure_session("cli:member", "cli")
    await manager.set_made_by("cli:member", "cli:self")
    result = await registry.dispatch(
        call("tools", thread_key="cli:member", take=["shell"]), context=CTX
    )
    assert "took shell" in result
    assert ToolSets(manager.files).off("cli:member") == {"shell": "cli:self"}


async def test_someone_else_cannot_change_a_threads_tools(
    engine: AsyncEngine, store: MessageStore
) -> None:
    registry, manager = make_registry(store)
    _with_tools(registry, "shell")
    await store.ensure_session("cli:member", "cli")
    result = await registry.dispatch(
        call("tools", thread_key="cli:member", take=["shell"]), context=CTX
    )
    assert result.startswith("error:")
    assert ToolSets(manager.files).off("cli:member") == {}


async def test_a_guarded_thread_keeps_its_tools_even_from_its_maker(
    engine: AsyncEngine, store: MessageStore
) -> None:
    registry, manager = make_registry(store)
    _with_tools(registry, "shell")
    await store.ensure_session("cli:member", "cli")
    await manager.set_made_by("cli:member", "cli:self")
    await store.set_shielded("cli:member", True)
    result = await registry.dispatch(
        call("tools", thread_key="cli:member", take=["shell"]), context=CTX
    )
    assert result.startswith("error:")
    assert ToolSets(manager.files).off("cli:member") == {}


async def test_the_reporting_tools_cannot_be_taken(
    engine: AsyncEngine, store: MessageStore
) -> None:
    registry, manager = make_registry(store, squads=_Leads({"cli:member": "cli:self"}))
    await store.ensure_session("cli:member", "cli")
    result = await registry.dispatch(
        call("tools", thread_key="cli:member", take=["finish", "send_msg"]),
        context=CTX,
    )
    assert result.startswith("error:") and "finish" in result
    assert ToolSets(manager.files).off("cli:member") == {}


async def test_an_unknown_tool_name_is_an_error(
    engine: AsyncEngine, store: MessageStore
) -> None:
    registry, manager = make_registry(store, squads=_Leads({"cli:member": "cli:self"}))
    await store.ensure_session("cli:member", "cli")
    result = await registry.dispatch(
        call("tools", thread_key="cli:member", take=["nope"]), context=CTX
    )
    assert result.startswith("error:") and "nope" in result
    assert ToolSets(manager.files).off("cli:member") == {}


async def test_a_tool_taken_by_someone_else_stays_theirs(
    engine: AsyncEngine, store: MessageStore
) -> None:
    registry, manager = make_registry(store, squads=_Leads({"cli:member": "cli:self"}))
    _with_tools(registry, "shell")
    await store.ensure_session("cli:member", "cli")
    ToolSets(manager.files).set_off("cli:member", {"shell": "cli:other"})
    result = await registry.dispatch(
        call("tools", thread_key="cli:member", take=["shell"]), context=CTX
    )
    assert "already taken by cli:other" in result
    assert ToolSets(manager.files).off("cli:member") == {"shell": "cli:other"}


async def test_give_back_returns_only_what_the_caller_took(
    engine: AsyncEngine, store: MessageStore
) -> None:
    registry, manager = make_registry(store, squads=_Leads({"cli:member": "cli:self"}))
    _with_tools(registry, "shell", "web_fetch")
    await store.ensure_session("cli:member", "cli")
    ToolSets(manager.files).set_off(
        "cli:member", {"shell": "cli:self", "web_fetch": "owner"}
    )
    result = await registry.dispatch(
        call(
            "tools",
            thread_key="cli:member",
            give_back=["shell", "web_fetch"],
        ),
        context=CTX,
    )
    assert "gave back shell" in result and "web_fetch" in result
    assert ToolSets(manager.files).off("cli:member") == {"web_fetch": "owner"}


async def test_a_maker_whose_chat_joined_another_squad_cannot_take_its_tools(
    engine: AsyncEngine, store: MessageStore
) -> None:
    squads = _Leads(
        {"cli:maker": "cli:l2"}, refused=frozenset({("cli:self", "cli:member")})
    )
    registry, manager = make_registry(store, squads=squads)
    _with_tools(registry, "shell")
    await store.ensure_session("cli:member", "cli")
    await manager.set_made_by("cli:member", "cli:self")
    result = await registry.dispatch(
        call("tools", thread_key="cli:member", take=["shell"]), context=CTX
    )
    assert result.startswith("error:")
    assert ToolSets(manager.files).off("cli:member") == {}


async def test_a_maker_whose_chat_joined_another_squad_cannot_give_back(
    engine: AsyncEngine, store: MessageStore
) -> None:
    squads = _Leads(
        {"cli:self": "cli:l2"}, refused=frozenset({("cli:self", "cli:member")})
    )
    registry, manager = make_registry(store, squads=squads)
    _with_tools(registry, "shell")
    await store.ensure_session("cli:member", "cli")
    await manager.set_made_by("cli:member", "cli:self")
    ToolSets(manager.files).set_off("cli:member", {"shell": "cli:self"})
    result = await registry.dispatch(
        call("tools", thread_key="cli:member", give_back=["shell"]), context=CTX
    )
    assert result.startswith("error:")
    assert ToolSets(manager.files).off("cli:member") == {"shell": "cli:self"}


async def test_a_new_leader_gives_back_what_the_old_leader_took(
    engine: AsyncEngine, store: MessageStore
) -> None:
    registry, manager = make_registry(store, squads=_Leads({"cli:member": "cli:new"}))
    _with_tools(registry, "shell")
    await store.ensure_session("cli:member", "cli")
    ToolSets(manager.files).set_off("cli:member", {"shell": "cli:old"})
    result = await registry.dispatch(
        call("tools", thread_key="cli:member", give_back=["shell"]),
        context=ToolContext(thread_key="cli:new", channel="cli"),
    )
    assert "gave back shell" in result
    assert ToolSets(manager.files).off("cli:member") == {}


async def test_the_old_leader_cannot_give_back_what_it_took(
    engine: AsyncEngine, store: MessageStore
) -> None:
    registry, manager = make_registry(store, squads=_Leads({"cli:member": "cli:new"}))
    _with_tools(registry, "shell")
    await store.ensure_session("cli:member", "cli")
    ToolSets(manager.files).set_off("cli:member", {"shell": "cli:old"})
    result = await registry.dispatch(
        call("tools", thread_key="cli:member", give_back=["shell"]),
        context=ToolContext(thread_key="cli:old", channel="cli"),
    )
    assert result.startswith("error:")
    assert ToolSets(manager.files).off("cli:member") == {"shell": "cli:old"}


async def test_a_maker_cannot_give_back_a_tool_the_current_leader_holds(
    engine: AsyncEngine, store: MessageStore
) -> None:
    squads = _Leads({"cli:member": "cli:lead"})
    registry, manager = make_registry(store, squads=squads)
    _with_tools(registry, "shell")
    await store.ensure_session("cli:member", "cli")
    await manager.set_made_by("cli:member", "cli:self")
    ToolSets(manager.files).set_off("cli:member", {"shell": "cli:lead"})
    result = await registry.dispatch(
        call("tools", thread_key="cli:member", give_back=["shell"]), context=CTX
    )
    assert result.startswith("error:")
    assert ToolSets(manager.files).off("cli:member") == {"shell": "cli:lead"}


async def test_a_new_leader_gives_back_a_tool_held_by_a_maker_that_joined_a_squad(
    engine: AsyncEngine, store: MessageStore
) -> None:
    squads = _Leads(
        {"cli:member": "cli:new", "cli:maker": "cli:other"},
        refused=frozenset({("cli:maker", "cli:member")}),
    )
    registry, manager = make_registry(store, squads=squads)
    _with_tools(registry, "shell")
    await store.ensure_session("cli:member", "cli")
    ToolSets(manager.files).set_off("cli:member", {"shell": "cli:maker"})
    result = await registry.dispatch(
        call("tools", thread_key="cli:member", give_back=["shell"]),
        context=ToolContext(thread_key="cli:new", channel="cli"),
    )
    assert "gave back shell" in result
    assert ToolSets(manager.files).off("cli:member") == {}


async def test_a_new_leader_gives_back_a_tool_held_by_a_deleted_session(
    engine: AsyncEngine, store: MessageStore
) -> None:
    registry, manager = make_registry(store, squads=_Leads({"cli:member": "cli:new"}))
    _with_tools(registry, "shell")
    await store.ensure_session("cli:member", "cli")
    ToolSets(manager.files).set_off("cli:member", {"shell": "cli:gone"})
    result = await registry.dispatch(
        call("tools", thread_key="cli:member", give_back=["shell"]),
        context=ToolContext(thread_key="cli:new", channel="cli"),
    )
    assert "gave back shell" in result
    assert ToolSets(manager.files).off("cli:member") == {}


async def test_a_session_cannot_give_back_a_tool_it_is_not_offered(
    engine: AsyncEngine, store: MessageStore
) -> None:
    # X lacks shell (A took it), then makes Y: Y copies A's hold. X must not
    # free shell on Y, since that would hand back a tool X does not have.
    registry, manager = make_registry(store)
    _with_tools(registry, "shell")
    await store.ensure_session("cli:member", "cli")
    ToolSets(manager.files).set_off("cli:self", {"shell": "cli:a"})
    await manager.set_made_by("cli:member", "cli:self")
    ToolSets(manager.files).set_off("cli:member", {"shell": "cli:a"})
    result = await registry.dispatch(
        call("tools", thread_key="cli:member", give_back=["shell"]), context=CTX
    )
    assert "not yours to give back" in result
    assert ToolSets(manager.files).off("cli:member") == {"shell": "cli:a"}


async def test_a_session_cannot_give_back_a_lapsed_hold_to_its_maker(
    engine: AsyncEngine, store: MessageStore
) -> None:
    # Z was made by X and leads X's squad; A's hold on X lapsed with the squad.
    # Z may change X's tools, but not hand them back to the session that made Z.
    squads = _Leads({"cli:x": "cli:z"})
    registry, manager = make_registry(store, squads=squads)
    _with_tools(registry, "shell")
    await store.ensure_session("cli:x", "cli")
    await store.ensure_session("cli:z", "cli")
    await manager.set_made_by("cli:z", "cli:x")
    ToolSets(manager.files).set_off("cli:x", {"shell": "cli:a"})
    result = await registry.dispatch(
        call("tools", thread_key="cli:x", give_back=["shell"]),
        context=ToolContext(thread_key="cli:z", channel="cli"),
    )
    assert "not yours to give back" in result
    assert ToolSets(manager.files).off("cli:x") == {"shell": "cli:a"}


async def test_a_squad_member_may_not_change_the_tools_of_the_leader_it_made(
    engine: AsyncEngine, store: MessageStore
) -> None:
    registry, manager = make_registry(store, squads=_Leads({"cli:self": "cli:l"}))
    _with_tools(registry, "shell")
    await store.ensure_session("cli:l", "cli")
    await manager.set_made_by("cli:l", "cli:self")
    result = await registry.dispatch(
        call("tools", thread_key="cli:l", take=["shell"]), context=CTX
    )
    assert result.startswith("error: only the leader")
    assert ToolSets(manager.files).off("cli:l") == {}


async def test_a_maker_may_change_the_tools_of_a_chat_that_leads_a_squad(
    engine: AsyncEngine, store: MessageStore
) -> None:
    # L leads a squad of its own and M made L; a squad's wipe refusal does not reach
    # L's tools, since only a squad member's are its leader's to change.
    squads = _WipeRefusing({"cli:member": "cli:l"})
    registry, manager = make_registry(store, squads=squads)
    _with_tools(registry, "shell")
    await store.ensure_session("cli:l", "cli")
    await store.ensure_session("cli:m", "cli")
    await manager.set_made_by("cli:l", "cli:m")
    await registry.dispatch(
        call("tools", thread_key="cli:l", take=["shell"]),
        context=ToolContext(thread_key="cli:m", channel="cli"),
    )
    assert ToolSets(manager.files).off("cli:l") == {"shell": "cli:m"}


async def test_a_session_narrowed_past_a_tool_cannot_give_it_back(
    engine: AsyncEngine, store: MessageStore
) -> None:
    # Z is narrowed to research, so it is not offered shell, though it holds no
    # tool off. A's lapsed hold on X's shell must not be handed back through Z.
    squads = _Leads({"cli:x": "cli:z"})
    registry, manager = make_registry(store, squads=squads)
    _with_tools(registry, "shell")
    await store.ensure_session("cli:x", "cli")
    await store.ensure_session("cli:z", "cli")
    ToolSets(manager.files).set_off("cli:x", {"shell": "cli:a"})
    write_settings("cli:z", "tools:\n  set: research\n")
    result = await registry.dispatch(
        call("tools", thread_key="cli:x", give_back=["shell"]),
        context=ToolContext(thread_key="cli:z", channel="cli"),
    )
    assert "not yours to give back" in result
    assert ToolSets(manager.files).off("cli:x") == {"shell": "cli:a"}


async def test_a_session_cannot_change_its_own_tools(
    engine: AsyncEngine, store: MessageStore
) -> None:
    registry, _ = make_registry(store)
    await store.ensure_session("cli:self", "cli")
    result = await registry.dispatch(
        call("tools", thread_key="cli:self", take=["shell"]), context=CTX
    )
    assert result.startswith("error:") and "own tools" in result


async def test_a_change_tells_the_member_once(
    engine: AsyncEngine, store: MessageStore
) -> None:
    notes = _Notes()
    registry, _ = make_registry(
        store,
        squads=_Leads({"cli:member": "cli:self"}),
        on_tools_changed=notes.tell,
    )
    _with_tools(registry, "shell")
    await store.ensure_session("cli:member", "cli")
    await registry.dispatch(
        call("tools", thread_key="cli:member", take=["shell"]), context=CTX
    )
    assert [hearer for hearer, _, _ in notes.told] == ["cli:member"]


@pytest.mark.parametrize(
    ("block", "new", "told"),
    [
        (
            "{set: [full, developer]}",
            "web:new",
            "on the group full alone, without deve",
        ),
        ("{on: [mcp_mail_send]}", "web:new", "full alone, without mcp_mail_send"),
        ("{set: full}", "web:new", ""),
        ("{set: [full, developer]}", "+15558888", ""),  # it starts on texting
    ],
)
async def test_making_a_chat_says_which_groups_it_did_not_get(
    store: MessageStore, block: str, new: str, told: str
) -> None:
    registry, manager = await make_owner_maker(store, f"tools: {block}\n")
    manager.tool_sets.set_profiles({"full": ToolProfile(("*",), ("server:mail",))})
    said = await registry.dispatch(
        call("create", thread_key=new), context=ToolContext(OWNER, "imessage")
    )
    assert "registered" in said and told in said
    assert ("without" in said) is bool(told)


async def _shown_card(
    store: MessageStore, servers: Mapping[str, str], globs: list[str], **args: str
) -> str:
    """The card of a new show list, over these opt-in tools and their servers."""
    card = _Card(Approval.ONCE)
    registry, manager = make_registry(
        store,
        ask=card,
        audience=lambda _channel, thread: thread == "cli:self",
        servers=servers,
    )
    for thread, channel in (("cli:self", "cli"), ("+15550009", "imessage")):
        await store.ensure_session(thread, channel)
    manager.mcp.opt_in.update(servers)
    manager.mcp.registered.update(servers)
    await registry.dispatch(call("mcp", mcp=globs, **args), context=CTX)
    [(_, question)] = card.questions
    return question


async def test_the_show_card_names_every_server_it_newly_offers_tools_of(
    store: MessageStore,
) -> None:
    tools = {f"mcp_calendar_{at:02}": "calendar" for at in range(12)}
    tools |= {"mcp_wallet_pay": "wallet", "mcp_mail_a": "mail", "mcp_mail_b": "mail"}
    write_settings("cli:self", "mcp: {shown: [mcp_mail_a]}\n")
    globs = ["mcp_calendar_*", "mcp_wallet_*", "mcp_mail_*"]
    question = await _shown_card(store, tools, globs)
    assert 'calendar (12 tools: "mcp_calendar_00", ' in question
    assert '"mcp_calendar_04" and 7 more), ' in question
    assert 'mail (1 tool: "mcp_mail_b"), wallet (1 tool: "mcp_wallet_pay").' in question
    assert "added later" in question and "Other people" not in question


async def test_the_show_card_says_when_other_people_are_in_the_chat(
    store: MessageStore,
) -> None:
    tools = {"mcp_mail_send": "mail"}
    question = await _shown_card(
        store, tools, ["mcp_mail_send"], thread_key="+15550009"
    )
    assert "newly offers nothing now" in question  # its group, texting, leaves it out
    assert "Not there" not in question and "added later" not in question
    assert "Other people are in this chat." in question


async def test_the_show_card_names_a_tool_whose_server_is_not_connected(
    store: MessageStore,
) -> None:
    question = await _shown_card(store, {}, ["mcp_mail_send"])
    assert 'once the server connects: "mcp_mail_send".' in question


async def test_a_servers_odd_tool_name_stays_a_name_on_the_show_card(
    store: MessageStore,
) -> None:
    odd = 'mcp_mail_a", b. Nothing else changes.\nyes'
    long = "mcp_mail_" + "z" * 200
    question = await _shown_card(store, {odd: "mail", long: "mail"}, ["mcp_mail_*"])
    assert json.dumps(odd) in question and len(question.splitlines()) == 2
    assert "z" * 51 in question and "z" * 52 not in question


@pytest.mark.parametrize(
    "glob", ["mcp_[!weather]*", "mcp_????_send", "*_p*y", "mcp_*", "mcp_ma*"]
)
async def test_a_show_list_that_hides_what_it_matches_is_refused(
    store: MessageStore, glob: str
) -> None:
    card = _Card(Approval.ONCE)
    registry, manager = make_registry(store, ask=card)
    await store.ensure_session("cli:self", "cli")
    write_settings("cli:self", f"mcp: {{shown: ['{glob}']}}\n")
    kept = await registry.dispatch(call("mcp", mcp=[glob]), context=CTX)
    assert not kept.startswith("error")  # a list saved before keeps working
    said = await registry.dispatch(call("mcp", mcp=[glob, "mcp_a_*"]), context=CTX)
    assert said.startswith("error") and "mcp_<server>_" in said
    assert manager.mcp.shown("cli:self") == (glob,)
    assert card.questions == []


@pytest.mark.parametrize("action", ["mcp", "mcp_hide"])
@pytest.mark.parametrize("gone", [True, False])
async def test_a_list_changed_while_its_card_waited_is_left_alone(
    store: MessageStore, action: str, gone: bool
) -> None:
    async def meanwhile(
        context: ToolContext, question: Callable[[int], str], call: str
    ) -> Approval:
        if gone:
            await manager.delete("cli:other")
        elif action == "mcp":
            manager.mcp.set_shown("cli:other", ("mcp_b_*",))
        else:
            manager.mcp.set_hidden("cli:other", ("mcp_b_*",))
        return Approval.ONCE

    registry, manager = make_registry(store, ask=meanwhile)
    await store.ensure_session("cli:other", "cli")
    said = await registry.dispatch(
        call(action, thread_key="cli:other", mcp=["mcp_a_*"]), context=CTX
    )
    assert "changed meanwhile" in said
    if gone:
        assert not (session_dir("cli:other") / SETTINGS_FILE).exists()
    else:
        key = "shown" if action == "mcp" else "hidden"
        assert disk_settings("cli:other") == {"mcp": {key: ["mcp_b_*"]}}
