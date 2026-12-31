"""Whole-daemon integration through build_app: the production wiring with
only the LLM provider swapped (PRD #183 testing seam)."""

import asyncio
import contextlib
import json
import socket
from collections.abc import AsyncIterator
from contextlib import AbstractContextManager
from pathlib import Path
from typing import Any

import httpx
import pytest

from chief.adapters.base import Message
from chief.agent.windows import WindowResolver
from chief.approval_tools import PENDING_NOTE
from chief.audit import AUDIT_NAME
from chief.boot.app import App, build_app
from chief.boot.mcp import build_mcp_configs
from chief.boot.wiring import build_compactor, build_provider
from chief.bus import Event
from chief.config import AliasSpec, BackendSpec, Config, load_config
from chief.entrypoint import tell_after_resumes
from chief.gate_text import pending_text
from chief.home import code_dir
from chief.mcpclient.manager import ServerConfig
from chief.persistence.chat_schedules import SCHEDULES_CHANGED
from chief.persistence.db import init_schema, make_engine, make_session_factory
from chief.persistence.session_dirs import session_dir
from chief.persistence.session_files import SETTINGS_FILE
from chief.persistence.store import MessageStore
from chief.policy import RICH, StreamPolicy
from chief.provider.anthropic import AnthropicProvider
from chief.provider.base import Completion, Provider, ToolCall
from chief.provider.openrouter import OpenRouterProvider
from chief.provider.router import RouterProvider
from chief.provider.sampling import SamplingPolicy
from chief.restart.controller import RestartController
from chief.restart.inflight import InflightLog
from tests.fakes import (
    CapturingAdapter,
    FakeProvider,
    disk_settings,
    text_turn,
    tool_turn,
)
from tests.provider.test_sampling import Backend, refuse_effort_except

Streams = tuple[asyncio.StreamReader, asyncio.StreamWriter]


def make_config(tmp_path: Path, sock: Path, **overrides: Any) -> Config:
    settings: dict[str, Any] = {
        "models": {"default": "test-model"},
        "classifiers_dir": code_dir() / "core-classifiers",
        "db_path": tmp_path / "chief.db",
        "socket_path": sock,
        **overrides,
    }
    return Config(**settings)


async def boot(config: Config, provider: Provider | None) -> tuple[App, Streams]:
    app = await build_app(config, provider=provider)
    await app.start()
    streams = await asyncio.open_unix_connection(str(config.socket_path))
    return app, streams


async def shutdown(app: App, streams: Streams) -> None:
    streams[1].close()
    await app.stop()


def send_frame(streams: Streams, text: str, thread: str = "t1") -> None:
    streams[1].write(json.dumps({"thread": thread, "text": text}).encode() + b"\n")


async def read_finals(
    streams: Streams, count: int, *, announcements: bool = False
) -> list[dict[str, Any]]:
    """Read ``count`` final frames. Gate tool-call announcements ("⚙ …") are
    skipped unless asked for — one precedes every non-card gated call."""
    finals: list[dict[str, Any]] = []
    while len(finals) < count:
        line = await asyncio.wait_for(streams[0].readline(), timeout=5)
        assert line, "connection closed early"
        frame = json.loads(line)
        if frame["type"] != "final":
            continue
        if announcements or not frame["text"].startswith("⚙"):
            finals.append(frame)
    return finals


async def test_boot_answers_a_turn_when_no_packages_declare_hooks(
    tmp_path: Path, sock_path: Path
) -> None:
    # Regression: the hooks load phase must never block boot. With nothing
    # installed, load_hooks is a no-op and the daemon answers normally.
    provider = FakeProvider([text_turn("hello from chief")])
    app, streams = await boot(make_config(tmp_path, sock_path), provider)
    try:
        send_frame(streams, "hi", thread="t1")
        final = (await read_finals(streams, 1))[0]
        assert final["text"] == "hello from chief"
    finally:
        await shutdown(app, streams)


async def test_boot_over_the_old_layout_keeps_everything(
    tmp_path: Path, sock_path: Path
) -> None:
    # Before the state dir, both files sat in the data dir itself.
    config = make_config(tmp_path, sock_path)
    engine = make_engine(config.db_path)
    await init_schema(engine)
    old = MessageStore(make_session_factory(engine))
    said = [{"role": "user", "content": "hi"}, {"role": "assistant", "content": "yo"}]
    for thread in ("cli:t1", "cli:t2"):
        await old.ensure_session(thread, "socket")
        await old.append(thread, said)
    await engine.dispose()
    InflightLog(tmp_path).track("cli:t1", "socket", "owner", "unanswered")

    provider = FakeProvider([text_turn("still here")])
    app, streams = await boot(config, provider)
    try:
        assert app.inflight is not None
        (held,) = app.inflight.take_interrupted()
        assert held.text == "unanswered"
        send_frame(streams, "again", thread="t1")
        assert (await read_finals(streams, 1))[0]["text"] == "still here"
        listed = {row["thread"] for row in await app.store.list_sessions()}
        assert {"cli:t1", "cli:t2"} <= listed
        assert await app.store.load("cli:t2") == said
    finally:
        await shutdown(app, streams)
    for message, old_text in zip(provider.calls[0][1:3], ("hi", "yo"), strict=True):
        assert old_text in message["content"]


async def test_boot_disables_a_judge_written_before_scopes_were_required(
    tmp_path: Path, sock_path: Path
) -> None:
    # Unscoped, it would send every thread's messages to a model (#285).
    config = make_config(tmp_path, sock_path)
    app, streams = await boot(config, FakeProvider([]))
    for scope in ({}, {"scope": {"thread_key": "imessage:x"}}):
        await app.monitor_service.create(
            description="watch",
            watch_channel="imessage",
            wake_channel="cli",
            wake_thread="cli:t",
            predicate={"kind": "classifier", "classifier": "wake-judge", **scope},
        )
    await shutdown(app, streams)

    app, streams = await boot(config, FakeProvider([]))
    enabled = await app.monitor_service.list_monitors()
    await shutdown(app, streams)
    assert [row.predicate.get("scope") for row in enabled] == [
        {"thread_key": "imessage:x"}
    ]


async def test_boot_sweeps_orphan_session_directories(
    tmp_path: Path, sock_path: Path
) -> None:
    # A row delete that crashed before its directory delete leaves this behind.
    orphan = session_dir("web:gone")
    orphan.mkdir(parents=True)
    (orphan / SETTINGS_FILE).write_text("model: x\n")
    app, streams = await boot(make_config(tmp_path, sock_path), FakeProvider([]))
    try:
        assert not orphan.exists()
    finally:
        await shutdown(app, streams)


def routed(provider: Provider) -> Provider:
    """The provider the sampling policy hands each call to."""
    assert isinstance(provider, SamplingPolicy)
    return provider._inner


def test_build_provider_empty_config_is_plain_openrouter() -> None:
    provider = build_provider(Config(openrouter_api_key="k"))
    assert isinstance(routed(provider), OpenRouterProvider)


def test_build_provider_assembles_a_router_when_backends_configured() -> None:
    config = Config(
        provider_backends={
            "proxy": BackendSpec(base_url="http://127.0.0.1:8000/v1", api_key="x")
        },
        provider_aliases={"opus": AliasSpec(backend="proxy", model="claude-opus-4-8")},
    )
    assert isinstance(routed(build_provider(config)), RouterProvider)


def test_a_learned_alias_still_sizes_its_window_like_the_bare_model() -> None:
    # Only an alias onto a named backend skips the OpenRouter window lookup;
    # one the sampling policy learned is still the bare default-backend model.
    config = Config(
        provider_aliases={
            "z/glm-4": AliasSpec(backend="default", model="z/glm-4", effort="off"),
            "opus": AliasSpec(backend="proxy", model="claude-opus-4-8"),
        }
    )
    resolver = build_compactor(config, FakeProvider([]))._resolver
    assert isinstance(resolver, WindowResolver)
    assert resolver._aliases == {"opus"}


async def test_build_provider_writes_a_learned_off_to_its_config(
    tmp_path: Path,
) -> None:
    path = tmp_path / "config.yaml"
    path.write_text("models:\n  default: z/glm-4  # the cheap one\n")
    policy = build_provider(Config(), path)
    assert isinstance(policy, SamplingPolicy)
    policy._inner = Backend(refuse_effort_except())
    async for _ in policy.stream(model="z/glm-4", messages=[], tools=[]):
        pass
    assert "# the cheap one" in path.read_text()
    assert load_config(path).provider_aliases["z/glm-4"].effort == "off"


def test_build_provider_builds_an_anthropic_backend_by_kind() -> None:
    config = Config(
        provider_backends={
            "anthropic": BackendSpec(
                base_url="https://api.anthropic.com/v1", api_key="k", kind="anthropic"
            )
        },
        provider_aliases={
            "haiku": AliasSpec(backend="anthropic", model="claude-haiku-5-5")
        },
    )
    router = routed(build_provider(config))
    assert isinstance(router, RouterProvider)
    backend, real_model = router._route("haiku")
    assert isinstance(backend, AnthropicProvider)
    assert real_model == "claude-haiku-5-5"


async def test_build_provider_sends_no_temperature_to_an_anthropic_backend() -> None:
    config = Config(
        provider_backends={
            "anthropic": BackendSpec(
                base_url="https://api.anthropic.com/v1", api_key="k", kind="anthropic"
            )
        },
        provider_aliases={
            "haiku": AliasSpec(backend="anthropic", model="claude-haiku-5-5")
        },
    )
    policy = build_provider(config)
    assert isinstance(policy, SamplingPolicy)
    policy._inner = backend = Backend()
    for model in ("haiku", "z/glm-4"):
        async for _ in policy.stream(model=model, messages=[], tools=[]):
            pass
    assert [sent.temperature for sent in backend.sent] == [False, True]


def test_build_provider_rejects_an_alias_to_an_unknown_backend() -> None:
    config = Config(
        provider_backends={
            "proxy": BackendSpec(base_url="http://127.0.0.1:8000/v1", api_key="x")
        },
        provider_aliases={"opus": AliasSpec(backend="typo", model="m")},
    )
    with pytest.raises(ValueError, match="opus.*typo"):
        build_provider(config)


def test_build_mcp_configs_translates_yaml_entries_to_server_configs() -> None:
    config = Config(
        mcp_servers={
            "http_server": {"url": "http://127.0.0.1:9000"},
            "stdio_server": {
                "command": ["python", "server.py"],
                "env": {"API_KEY": "secret"},
                "cwd": "/srv/mcp",
                "timeout": 90,
            },
            "bare_stdio": {"command": ["mcp-tool"]},
        }
    )
    mcp_configs = build_mcp_configs(config)
    by_name = {sc.name: sc for sc in mcp_configs}

    assert by_name["http_server"] == ServerConfig(
        name="http_server", url="http://127.0.0.1:9000"
    )
    assert by_name["stdio_server"] == ServerConfig(
        name="stdio_server",
        command=("python", "server.py"),
        env={"API_KEY": "secret"},
        cwd="/srv/mcp",
        timeout=90.0,
    )
    # No env/cwd/timeout declared: both stay None, timeout defaults to 30s.
    assert by_name["bare_stdio"] == ServerConfig(
        name="bare_stdio", command=("mcp-tool",)
    )
    assert by_name["bare_stdio"].timeout == 30.0


def test_build_mcp_configs_empty_config_yields_no_servers() -> None:
    mcp_configs = build_mcp_configs(Config())
    assert mcp_configs == ()


def test_build_mcp_configs_rejects_non_numeric_timeout_without_crashing_boot(
    caplog: pytest.LogCaptureFixture,
) -> None:
    config = Config(
        mcp_servers={
            "good": {"url": "http://127.0.0.1:9000"},
            "bad": {"url": "http://127.0.0.1:9001", "timeout": "not-a-number"},
        }
    )
    with caplog.at_level("WARNING"):
        mcp_configs = build_mcp_configs(config)
    names = {sc.name for sc in mcp_configs}
    assert names == {"good"}
    assert "bad" in caplog.text


def test_build_mcp_configs_rejects_non_positive_timeout_without_crashing_boot(
    caplog: pytest.LogCaptureFixture,
) -> None:
    config = Config(
        mcp_servers={
            "good": {"url": "http://127.0.0.1:9000"},
            "bad": {"url": "http://127.0.0.1:9001", "timeout": 0},
        }
    )
    with caplog.at_level("WARNING"):
        mcp_configs = build_mcp_configs(config)
    names = {sc.name for sc in mcp_configs}
    assert names == {"good"}
    assert "bad" in caplog.text


async def test_nonweb_turn_ticks_through_real_dispatch(
    tmp_path: Path, sock_path: Path
) -> None:
    # Central mechanism, end to end: a completed turn on a non-web channel runs
    # through the real dispatcher → session → hub and lands one coarse tick on a
    # browser observer — the whole "watch any thread from the web" slice, with a
    # system-sender wake standing in for a monitor/cron turn.
    app, streams = await boot(
        make_config(tmp_path, sock_path), FakeProvider([text_turn("hi back")])
    )
    queue = app.hub.listen()
    try:
        await app.dispatcher.handle(
            Message(
                channel="cli",
                sender="system",
                thread_key="cli:home",
                text="ping",
            )
        )
        tick = await _next_of(queue, "tick")
        assert tick == {
            "type": "tick",
            "thread": "cli:home",
            "channel": "cli",
        }
    finally:
        await shutdown(app, streams)


def _drain_hub(queue: asyncio.Queue[dict[str, Any]]) -> list[dict[str, Any]]:
    frames = []
    while not queue.empty():
        frames.append(queue.get_nowait())
    # Status frames come and go with each turn lock; these tests read the turn frames.
    return [f for f in frames if f["type"] != "session_status"]


async def _next_of(queue: asyncio.Queue[dict[str, Any]], kind: str) -> dict[str, Any]:
    while True:
        frame = await asyncio.wait_for(queue.get(), timeout=5)
        if frame["type"] == kind:
            return frame


async def test_focused_nonweb_turn_streams_over_real_dispatch(
    tmp_path: Path, sock_path: Path
) -> None:
    # Central mechanism end to end: a client tapped into a non-web thread gets
    # that turn's inbound text, a name-only tool tick as the call fires, live
    # deltas, and the coarse tick — real dispatcher → session → loop → hub →
    # subscribed queue, with a system-sender wake standing in for a monitor.
    call = ToolCall(
        id="c1",
        name="read_file",
        arguments={"path": "packages/build-imessage/manifest.yaml"},
    )
    provider = FakeProvider(
        [[Completion(text="", tool_calls=(call,))], text_turn("read the manifest")]
    )
    # cli defaults coarse; opt it into RICH to keep this slice's rich-stream intent.
    config = make_config(tmp_path, sock_path, stream_channel_defaults={"cli": RICH})
    app, streams = await boot(config, provider)
    queue = app.hub.listen("cli:home")
    try:
        await app.dispatcher.handle(
            Message(channel="cli", sender="system", thread_key="cli:home", text="ping")
        )
        frames = _drain_hub(queue)
    finally:
        await shutdown(app, streams)
    by_type = {f["type"]: f for f in frames}
    assert by_type["inbound"] == {
        "type": "inbound",
        "thread": "cli:home",
        "text": "ping",
    }
    # Name only — no args/result on the wire (they load via lazy fetch, AC6).
    assert by_type["tool"] == {
        "type": "tool",
        "thread": "cli:home",
        "call_id": "c1",
        "name": "read_file",
    }
    assert [f for f in frames if f["type"] == "delta"], "expected live deltas"
    assert by_type["tick"]["thread"] == "cli:home"


async def test_two_focused_clients_get_independent_streams(
    tmp_path: Path, sock_path: Path
) -> None:
    # AC4: two clients focused on different threads each receive their own rich
    # stream; the other sees only the broadcast coarse tick, never its deltas.
    provider = FakeProvider([text_turn("aye"), text_turn("bee")])
    config = make_config(tmp_path, sock_path, stream_channel_defaults={"cli": RICH})
    app, streams = await boot(config, provider)
    q_a = app.hub.listen("cli:a")
    q_b = app.hub.listen("cli:b")
    try:
        await app.dispatcher.handle(
            Message(channel="cli", sender="system", thread_key="cli:a", text="pa")
        )
        a_first, b_first = _drain_hub(q_a), _drain_hub(q_b)
        await app.dispatcher.handle(
            Message(channel="cli", sender="system", thread_key="cli:b", text="pb")
        )
        a_second, b_second = _drain_hub(q_a), _drain_hub(q_b)
    finally:
        await shutdown(app, streams)
    # The cli:a turn: q_a streams its rich frames, q_b gets only the coarse tick.
    assert {"inbound", "delta", "final", "tick"} <= {f["type"] for f in a_first}
    assert [f["type"] for f in b_first] == ["tick"]
    assert b_first[0]["thread"] == "cli:a"
    # The cli:b turn: mirror image.
    assert {"inbound", "delta", "final", "tick"} <= {f["type"] for f in b_second}
    assert [f["type"] for f in a_second] == ["tick"]
    assert a_second[0]["thread"] == "cli:b"


async def test_persisted_row_policy_drives_real_hub_output(
    tmp_path: Path, sock_path: Path
) -> None:
    # A session-row stream_policy (deltas off, tools on) drives the real
    # dispatcher → session → loop → hub end to end: the tapped observer sees the
    # tool tick but no delta, proving the persisted override gates live output.
    call = ToolCall(id="c1", name="read_file", arguments={"path": "x"})
    provider = FakeProvider(
        [[Completion(text="", tool_calls=(call,))], text_turn("done")]
    )
    app, streams = await boot(make_config(tmp_path, sock_path), provider)
    try:
        await app.store.ensure_session("cli:home", "cli")
        await app.store.set_stream_policy(
            "cli:home", StreamPolicy(deltas=False, tools=True, results="lazy").to_dict()
        )
        queue = app.hub.listen("cli:home")
        await app.dispatcher.handle(
            Message(channel="cli", sender="system", thread_key="cli:home", text="ping")
        )
        frames = _drain_hub(queue)
    finally:
        await shutdown(app, streams)
    types = [f["type"] for f in frames]
    assert "tool" in types
    assert "delta" not in types


async def test_switch_model_is_gated_and_persists_the_override(
    tmp_path: Path, sock_path: Path
) -> None:
    switch = ToolCall(id="c1", name="switch_model", arguments={"model": "opus"})
    provider = FakeProvider(
        [[Completion(text="", tool_calls=(switch,))], text_turn("switched")]
    )
    # `opus` has to be a configured alias to be accepted — a bare name that
    # routes nowhere is rejected before it can wedge the thread.
    config = make_config(
        tmp_path,
        sock_path,
        provider_aliases={"opus": AliasSpec(backend="proxy", model="claude-opus-4-8")},
    )
    app, streams = await boot(config, provider)
    try:
        send_frame(streams, "use opus please", thread="t1")
        card = (await read_finals(streams, 1))[0]
        assert "approve tool call switch_model" in card["text"]
        send_frame(streams, "yes 1", thread="t1")
        final = (await read_finals(streams, 1))[0]
        assert final["text"] == "switched"
        assert disk_settings("cli:t1").get("model") == "opus"
    finally:
        await shutdown(app, streams)


async def test_agent_creates_a_monitor_and_it_fires(
    tmp_path: Path, sock_path: Path
) -> None:
    create = ToolCall(
        id="c1",
        name="monitor",
        arguments={
            "action": "create",
            "description": "urgent watcher",
            "pattern": "urgent",
        },
    )
    provider = FakeProvider(
        [
            [Completion(text="", tool_calls=(create,))],
            text_turn("watching for urgent messages"),
            # No TypeSafe key: the injection screen's fallback turn, passing.
            text_turn("CLEAN"),
            text_turn("monitor woke me, on it"),
        ]
    )
    config = make_config(tmp_path, sock_path, gate_approved=("monitor",))
    app, streams = await boot(config, provider)
    try:
        send_frame(streams, "watch this channel for urgent stuff", thread="t1")
        first = await read_finals(streams, 1)
        assert first[0]["text"] == "watching for urgent messages"
        monitors = await app.monitor_service.list_monitors()
        assert len(monitors) == 1
        assert monitors[0].wake_thread == "cli:t1"

        # A stranger's urgent message on the watched channel wakes t1 through
        # the monitor. (Owner messages already dispatch, so monitors skip them.)
        await app.bus.publish(
            Event(
                type="message.inbound",
                channel="cli",
                payload={
                    "thread_key": "cli:stranger",
                    "sender": "+15559998888",
                    "text": "URGENT: the roof is leaking",
                },
            )
        )
        final = (await read_finals(streams, 1))[0]
        assert final["thread"] == "cli:t1"
        assert final["text"] == "monitor woke me, on it"
    finally:
        await shutdown(app, streams)


async def test_agent_reads_a_bundled_package_manifest(
    tmp_path: Path, sock_path: Path
) -> None:
    # Discovery is read-tool driven now: read_file is read_only, so it needs
    # no approval, and it reaches the bundled manifests under packages/. The
    # checkout is named absolutely: the test runs from a temp folder.
    manifest = code_dir() / "packages/build-imessage/manifest.yaml"
    call = ToolCall(id="c1", name="read_file", arguments={"path": str(manifest)})
    provider = FakeProvider(
        [[Completion(text="", tool_calls=(call,))], text_turn("read the manifest")]
    )
    app, streams = await boot(make_config(tmp_path, sock_path), provider)
    try:
        send_frame(streams, "what does build-imessage need?", thread="t1")
        final = (await read_finals(streams, 1))[0]
        assert final["text"] == "read the manifest"
        result = provider.calls[1][-1]
        assert result["role"] == "tool"
        assert "build-imessage" in result["content"]
        assert "screening" in result["content"]
    finally:
        await shutdown(app, streams)


async def test_uncarded_tool_call_is_announced_on_the_channel(
    tmp_path: Path, sock_path: Path
) -> None:
    """A call that needs no approval still shows up on the owner's surface."""
    call = ToolCall(
        id="c1",
        name="read_file",
        arguments={"path": "packages/build-imessage/manifest.yaml"},
    )
    provider = FakeProvider(
        [[Completion(text="", tool_calls=(call,))], text_turn("done")]
    )
    app, streams = await boot(make_config(tmp_path, sock_path), provider)
    try:
        send_frame(streams, "read it", thread="t1")
        frames = await read_finals(streams, 2, announcements=True)
        assert frames[0]["thread"] == "cli:t1"
        assert frames[0]["text"].startswith("⚙ read_file")
        assert "manifest.yaml" in frames[0]["text"]
        assert frames[1]["text"] == "done"
    finally:
        await shutdown(app, streams)


async def test_announcements_are_off_when_configured(
    tmp_path: Path, sock_path: Path
) -> None:
    call = ToolCall(
        id="c1",
        name="read_file",
        arguments={"path": "packages/build-imessage/manifest.yaml"},
    )
    provider = FakeProvider(
        [[Completion(text="", tool_calls=(call,))], text_turn("done")]
    )
    config = make_config(tmp_path, sock_path, gate_announce=False)
    app, streams = await boot(config, provider)
    try:
        send_frame(streams, "read it", thread="t1")
        frames = await read_finals(streams, 1, announcements=True)
        assert frames[0]["text"] == "done"
    finally:
        await shutdown(app, streams)


def carding_config(tmp_path: Path, sock: Path, **overrides: Any) -> Config:
    """``schedule`` is allowed outright; listing it makes a call that cards."""
    return make_config(
        tmp_path, sock, **{"gate_always_ask": ("schedule",), **overrides}
    )


async def test_gray_tool_raises_an_approval_card_first_answer_wins(
    tmp_path: Path, sock_path: Path
) -> None:
    create = ToolCall(
        id="c1",
        name="schedule",
        arguments={
            "action": "create",
            "description": "daily checkin",
            "spec": "0 9 * * *",
            "prompt": "say hi",
        },
    )
    provider = FakeProvider(
        [[Completion(text="", tool_calls=(create,))], text_turn("scheduled")]
    )
    app, streams = await boot(carding_config(tmp_path, sock_path), provider)
    try:
        send_frame(streams, "remind me daily", thread="t1")
        card = (await read_finals(streams, 1))[0]
        assert "approve tool call schedule" in card["text"]
        send_frame(streams, "yes 1", thread="t1")
        final = (await read_finals(streams, 1))[0]
        assert final["text"] == "scheduled"
        schedules = await app.cron_service.list_enabled()
        assert len(schedules) == 1
        assert schedules[0].spec == "0 9 * * *"
    finally:
        await shutdown(app, streams)


async def test_denied_card_blocks_the_tool(tmp_path: Path, sock_path: Path) -> None:
    create = ToolCall(
        id="c1",
        name="schedule",
        arguments={
            "action": "create",
            "description": "d",
            "spec": "@every 60",
            "prompt": "p",
        },
    )
    provider = FakeProvider(
        [[Completion(text="", tool_calls=(create,))], text_turn("understood, denied")]
    )
    app, streams = await boot(carding_config(tmp_path, sock_path), provider)
    try:
        send_frame(streams, "remind me", thread="t1")
        await read_finals(streams, 1)  # the card
        send_frame(streams, "no 1", thread="t1")
        final = (await read_finals(streams, 1))[0]
        assert final["text"] == "understood, denied"
        assert await app.cron_service.list_enabled() == []
        # The model was told the gate denied it.
        denied = provider.calls[1][-1]
        assert denied["role"] == "tool"
        assert "did not approve" in denied["content"]
    finally:
        await shutdown(app, streams)


WEB = "web:t1"


async def web_send(client: httpx.AsyncClient, text: str) -> None:
    resp = await client.post("/send", json={"thread": WEB, "text": text})
    assert resp.status_code == 202


async def next_reply(
    frames: asyncio.Queue[dict[str, Any]],
) -> list[dict[str, Any]]:
    """Collect frames until the next turn on the watched thread ends."""
    seen = [await asyncio.wait_for(frames.get(), 5)]
    while seen[-1]["type"] != "tick":
        seen.append(await asyncio.wait_for(frames.get(), 5))
    return seen


@contextlib.asynccontextmanager
async def web_cockpit(
    tmp_path: Path, sock_path: Path, provider: FakeProvider, **overrides: Any
) -> AsyncIterator[tuple[App, httpx.AsyncClient, asyncio.Queue[dict[str, Any]]]]:
    """A booted daemon, a logged-in web client and the frames of thread WEB."""
    # Port 0: the kernel picks a free one, and the client dials the app itself.
    config = carding_config(
        tmp_path, sock_path, web_password="hunter2", web_port=0, **overrides
    )
    app, streams = await boot(config, provider)
    assert app.web_server is not None
    client = httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app.web_server.app),
        base_url="http://web",
    )
    try:
        resp = await client.post("/login", data={"password": "hunter2"})
        client.cookies.update(resp.cookies)
        frames = app.hub.listen(WEB)
        yield app, client, frames
    finally:
        await client.aclose()
        await shutdown(app, streams)


DAILY_CHECKIN = {
    "action": "create",
    "description": "daily checkin",
    "spec": "0 9 * * *",
    "prompt": "say hi",
}


async def test_carded_call_parks_and_its_result_arrives_as_a_new_turn(
    tmp_path: Path, sock_path: Path
) -> None:
    provider = FakeProvider(
        [tool_turn("schedule", DAILY_CHECKIN), text_turn("asked"), text_turn("done")]
    )
    async with web_cockpit(tmp_path, sock_path, provider) as (app, client, frames):
        await web_send(client, "remind me daily")
        seen = await next_reply(frames)  # the turn went on without the answer
        [card] = [f for f in seen if f["type"] == "approval"]
        assert "(#1)" in card["question"]
        # Tool messages are time-stamped, so the notice ends the content.
        assert provider.calls[1][-1]["content"].endswith(pending_text(1))
        assert await app.cron_service.list_enabled() == []

        resp = await client.post("/approve", json={"id": 1, "answer": "yes"})
        assert resp.status_code == 200
        await next_reply(frames)

        [schedule] = await app.cron_service.list_enabled()
        assert schedule.spec == "0 9 * * *"
        # The outcome is the result of a synthetic approval_result call, and
        # nothing in the turn reads as something the owner typed.
        call = provider.calls[2]
        assert call[-2]["tool_calls"][0]["function"]["name"] == "approval_result"
        assert call[-1]["role"] == "tool" and "approved #1:" in call[-1]["content"]
        assert [m["content"] for m in call if m["role"] == "user"] == [
            "--- turn 1 ---\nremind me daily"
        ]


async def test_an_approve_during_a_stop_is_refused_and_the_call_does_not_run(
    tmp_path: Path, sock_path: Path
) -> None:
    provider = FakeProvider([tool_turn("schedule", DAILY_CHECKIN), text_turn("asked")])
    async with web_cockpit(tmp_path, sock_path, provider) as (app, client, frames):
        await web_send(client, "remind me daily")
        await next_reply(frames)
        app.dispatcher._approvals.begin_stop()  # type: ignore[union-attr]
        resp = await client.post("/approve", json={"id": 1, "answer": "yes"})
        assert resp.status_code == 409
        assert "was not taken" in resp.text
        assert await app.cron_service.list_enabled() == []


async def test_denied_parked_card_delivers_denied_and_reason_via_web(
    tmp_path: Path, sock_path: Path
) -> None:
    provider = FakeProvider(
        [tool_turn("schedule", DAILY_CHECKIN), text_turn("asked"), text_turn("ok")]
    )
    async with web_cockpit(tmp_path, sock_path, provider) as (app, client, frames):
        await web_send(client, "remind me daily")
        await next_reply(frames)
        resp = await client.post(
            "/approve", json={"id": 1, "answer": "no", "reason": "too early"}
        )
        assert resp.status_code == 200
        await next_reply(frames)
        delivered = provider.calls[2][-1]["content"]
        assert "denied by the owner: too early" in delivered
        assert await app.cron_service.list_enabled() == []


async def test_system_prompt_carries_the_pending_note(
    tmp_path: Path, sock_path: Path
) -> None:
    provider = FakeProvider([text_turn("hi")])
    app, streams = await boot(make_config(tmp_path, sock_path), provider)
    try:
        send_frame(streams, "hello", thread="t1")
        await read_finals(streams, 1)
    finally:
        await shutdown(app, streams)
    prompt = provider.calls[0][0]["content"]
    assert PENDING_NOTE.strip() in prompt
    assert "approval_result" in prompt, "the outcome's one legitimate channel"


async def test_skills_index_is_the_last_section(
    tmp_path: Path, sock_path: Path
) -> None:
    # The index is no longer part of the boot prompt: it is the last section of
    # the per-turn system message, after the base text and pending note.
    skill_dir = tmp_path / "skills" / "greet"
    skill_dir.mkdir(parents=True)
    (skill_dir / "SKILL.md").write_text(
        "---\nname: greet\ndescription: Greet someone warmly.\n---\nSay hi.\n"
    )
    provider = FakeProvider([text_turn("hi")])
    config = make_config(tmp_path, sock_path, skills_dir=tmp_path / "skills")
    app, streams = await boot(config, provider)
    try:
        send_frame(streams, "hello", thread="t1")
        await read_finals(streams, 1)
    finally:
        await shutdown(app, streams)
    prompt = provider.calls[0][0]["content"]
    assert "<skills>\n- greet: Greet someone warmly.\n</skills>" in prompt
    assert prompt.index(PENDING_NOTE.strip()) < prompt.index("<skills>")


def command_create(command: str) -> ToolCall:
    return ToolCall(
        id="c1",
        name="schedule",
        arguments={
            "action": "create",
            "description": "prune the cache",
            "spec": "0 4 * * *",
            "command": command,
        },
    )


async def test_scheduled_command_creation_raises_a_card(
    tmp_path: Path, sock_path: Path
) -> None:
    # gate_approved=("schedule",) is load-bearing: the gate raises no card for
    # this call, so any card that appears came from the tool itself.
    command = "rm -rf /tmp/chief-cache"
    provider = FakeProvider(
        [
            [Completion(text="", tool_calls=(command_create(command),))],
            text_turn("scheduled"),
        ]
    )
    config = make_config(tmp_path, sock_path, gate_approved=("schedule",))
    app, streams = await boot(config, provider)
    try:
        send_frame(streams, "prune the cache nightly", thread="t1")
        card = (await read_finals(streams, 1))[0]
        assert command in card["text"]
        send_frame(streams, "yes 1", thread="t1")
        final = (await read_finals(streams, 1))[0]
        assert final["text"] == "scheduled"
        schedules = await app.cron_service.list_enabled()
        assert len(schedules) == 1
        assert schedules[0].command == command
    finally:
        await shutdown(app, streams)


async def test_declined_scheduled_command_creates_no_row(
    tmp_path: Path, sock_path: Path
) -> None:
    provider = FakeProvider(
        [
            [Completion(text="", tool_calls=(command_create("rm -rf /tmp/x"),))],
            text_turn("understood"),
        ]
    )
    config = make_config(tmp_path, sock_path, gate_approved=("schedule",))
    app, streams = await boot(config, provider)
    try:
        send_frame(streams, "prune the cache nightly", thread="t1")
        await read_finals(streams, 1)  # the tool's card
        send_frame(streams, "no 1", thread="t1")
        final = (await read_finals(streams, 1))[0]
        assert final["text"] == "understood"
        assert await app.cron_service.list_enabled() == []
        result = provider.calls[1][-1]
        assert result["role"] == "tool"
        assert "not created" in result["content"]
    finally:
        await shutdown(app, streams)


async def test_prompt_schedule_creation_raises_no_card(
    tmp_path: Path, sock_path: Path
) -> None:
    create = ToolCall(
        id="c1",
        name="schedule",
        arguments={
            "action": "create",
            "description": "daily checkin",
            "spec": "0 9 * * *",
            "prompt": "say hi",
        },
    )
    provider = FakeProvider(
        [[Completion(text="", tool_calls=(create,))], text_turn("scheduled")]
    )
    config = make_config(tmp_path, sock_path, gate_approved=("schedule",))
    app, streams = await boot(config, provider)
    try:
        send_frame(streams, "remind me daily", thread="t1")
        final = (await read_finals(streams, 1))[0]
        assert final["text"] == "scheduled"
        assert len(await app.cron_service.list_enabled()) == 1
    finally:
        await shutdown(app, streams)


async def test_web_send_drives_the_real_cross_channel_dispatch_path(
    tmp_path: Path, sock_path: Path
) -> None:
    # #277: an authed POST /send for the owner's non-web 1:1 thread runs through
    # the REAL dispatcher → session turn → the thread's registered origin
    # adapter (by text_owner, its only way out), and the final text mirrors to
    # the web hub. Only the model (FakeProvider) and the device transport (the
    # capturing adapter's send) are faked. (A stranger's thread stays quiet
    # instead: test_owner_audience.)
    # Port 0, so the test never collides with a live daemon on 8130.
    config = make_config(
        tmp_path,
        sock_path,
        web_password="hunter2",
        web_port=0,
        imessage_owner_handles=("+15551234567",),
    )
    provider = FakeProvider(
        [tool_turn("text_owner", {"text": "on my way"}), text_turn("told them")]
    )
    app, streams = await boot(config, provider)
    device = CapturingAdapter("imessage")
    app.dispatcher.register(device)
    assert app.web_server is not None
    client = httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app.web_server.app),
        base_url="http://web",
    )
    hub = app.hub.listen()  # coarse subscriber sees the outbound mirror tick
    try:
        await app.store.ensure_session("+15551234567", "imessage")
        resp = await client.post("/login", data={"password": "hunter2"})
        client.cookies.update(resp.cookies)
        resp = await client.post(
            "/send", json={"thread": "+15551234567", "text": "you around?"}
        )
        assert resp.status_code == 202
        tick = await _next_of(hub, "tick")
    finally:
        await client.aclose()
        await shutdown(app, streams)
    # The reply exited the thread's real origin adapter, keyed on its real key.
    assert device.sent == [("+15551234567", "on my way")]
    # …and mirrored to the hub as the coarse tick the cockpit watches.
    assert tick == {
        "type": "tick",
        "thread": "+15551234567",
        "channel": "imessage",
    }


async def test_stop_completes_while_a_web_events_stream_is_open(
    tmp_path: Path, sock_path: Path
) -> None:
    # Regression: an open web UI tab holds a /events SSE stream that only ends
    # when the hub closes. stop() used to await the web server's graceful
    # shutdown (which waits for every open connection) BEFORE closing the hub,
    # so any restart with a tab open hung forever holding the instance lock.
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        free_port = probe.getsockname()[1]
    config = make_config(
        tmp_path, sock_path, web_password="hunter2", web_port=free_port
    )
    app, streams = await boot(config, FakeProvider([]))
    base = f"http://127.0.0.1:{free_port}"
    async with httpx.AsyncClient(base_url=base, timeout=10) as client:
        for _ in range(100):  # start() only schedules uvicorn; wait for bind
            with contextlib.suppress(httpx.ConnectError):
                resp = await client.post("/login", data={"password": "hunter2"})
                break
            await asyncio.sleep(0.05)
        client.cookies.update(resp.cookies)
        opened = asyncio.Event()

        async def hold_events_open() -> None:
            async with client.stream("GET", "/events") as events:
                assert events.status_code == 200
                opened.set()
                async for _ in events.aiter_bytes():
                    pass

        reader = asyncio.create_task(hold_events_open())
        await asyncio.wait_for(opened.wait(), timeout=5)
        # Backstop for any other long-lived connection: graceful shutdown of
        # the web server is bounded, never "wait for every client forever".
        assert app.web_server is not None
        assert app.web_server.graceful_shutdown_seconds is not None
        streams[1].close()
        # Well under the backstop: the stream must END (hub closed first),
        # not merely be abandoned when the graceful-shutdown timeout fires.
        await asyncio.wait_for(app.stop(), timeout=3)
        reader.cancel()
        with contextlib.suppress(asyncio.CancelledError, httpx.HTTPError):
            await reader


async def test_boot_tells_the_owner_once_when_the_shell_is_unsandboxed(
    tmp_path: Path, sock_path: Path
) -> None:
    config = make_config(tmp_path, sock_path, shell_sandbox=False)
    app, streams = await boot(config, FakeProvider([]))
    await shutdown(app, streams)
    status = tmp_path / "state" / "shell-sandbox-status"
    assert status.read_text() == "turned off (shell.sandbox: false)"


async def test_boot_names_a_schedule_left_behind_once(
    tmp_path: Path, sock_path: Path
) -> None:
    config = make_config(tmp_path, sock_path)
    app, streams = await boot(config, FakeProvider([]))
    schedule = await app.cron_service.create(
        description="brief",
        spec="@every 60",
        wake_channel="web",
        wake_thread="web:ghost",
        prompt="say hi",
    )
    await shutdown(app, streams)

    for _ in range(2):  # no page is open, so only the transcript can keep it
        app, streams = await boot(config, FakeProvider([]))
        try:
            await tell_after_resumes(app, tmp_path, [], [], tmp_path)
            [notice] = await app.store.load("web:main")
            assert (
                f"#{schedule} [@every 60] brief -> wakes web:ghost"
                in (notice["content"])
            )
            assert len(await app.cron_service.list_enabled()) == 1
        finally:
            await shutdown(app, streams)


async def test_a_restart_waits_for_a_scheduled_command(
    tmp_path: Path, sock_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    counted: list[str] = []
    real = RestartController.outside_turn

    def outside_turn(self: RestartController) -> AbstractContextManager[None]:
        counted.append("command")
        return real(self)

    monkeypatch.setattr(RestartController, "outside_turn", outside_turn)
    app, streams = await boot(make_config(tmp_path, sock_path), FakeProvider([]))
    try:
        await app.cron_service.create(
            description="backup",
            spec="@every 0.05",
            wake_channel="cli",
            wake_thread="t1",
            command="true",
        )
        # The loop slept a full poll on finding no schedule at boot.
        await app.cron_service.stop()
        app.cron_service.start()
        async with asyncio.timeout(5):
            while not counted:
                await asyncio.sleep(0.02)
    finally:
        await shutdown(app, streams)


def ended_in_audit(app: App) -> list[tuple[int, str]]:
    """The schedules the audit log says ended, each with its deleted chat."""
    lines = (app.config.db_path.parent / AUDIT_NAME).read_text().splitlines()
    return [
        (entry["schedule"], entry["chat"])
        for entry in map(json.loads, lines)
        if entry["kind"] == "schedule_ended"
    ]


async def test_a_web_delete_ends_the_chats_schedules_and_tells_their_maker(
    tmp_path: Path, sock_path: Path
) -> None:
    provider = FakeProvider([])
    async with web_cockpit(tmp_path, sock_path, provider) as (app, client, _frames):
        await app.store.ensure_session("web:a", "web")
        await app.store.ensure_session("web:b", "web")
        schedule = await app.cron_service.create(
            description="brief",
            spec="@every 60",
            wake_channel="web",
            wake_thread="web:a",
            prompt="say hi",
            made_by="web:b",
        )

        resp = await client.post("/delete", json={"thread": "web:a"})

        assert resp.status_code == 200
        assert await app.cron_service.list_enabled() == []
        told = await app.store.unread_mail("web:b")
        assert len(told) == 1
        assert "schedules you made for it ended" in told[0].text
        assert ended_in_audit(app) == [(schedule, "web:a")]


async def test_a_web_delete_ends_a_command_that_is_running(
    tmp_path: Path, sock_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    beats = tmp_path / "beats"
    async with web_cockpit(tmp_path, sock_path, FakeProvider([])) as (app, client, _):
        await app.store.ensure_session("web:a", "web")
        schedule = await app.cron_service.create(
            description="beat",
            spec="@every 0.05",
            wake_channel="web",
            wake_thread="web:a",
            command=f"while :; do echo x >> '{beats}'; sleep 0.05; done",
        )
        # The loop slept a full poll on finding no schedule at boot.
        await app.cron_service.stop()
        app.cron_service.start()
        async with asyncio.timeout(20):
            while not beats.exists():
                await asyncio.sleep(0.02)

        resp = await client.post("/delete", json={"thread": "web:a"})

        assert resp.status_code == 200
        assert await app.cron_service.list_enabled() == []
        assert ended_in_audit(app) == [(schedule, "web:a")]
        async with asyncio.timeout(20):  # the kill may land just after the reply
            size = -1
            while size != (size := beats.stat().st_size):
                await asyncio.sleep(0.5)


async def test_a_web_delete_keeping_commands_ends_only_the_wake(
    tmp_path: Path, sock_path: Path
) -> None:
    async with web_cockpit(tmp_path, sock_path, FakeProvider([])) as (app, client, _):
        await app.store.ensure_session("web:a", "web")
        wake = await app.cron_service.create(
            description="brief",
            spec="@every 60",
            wake_channel="web",
            wake_thread="web:a",
            prompt="say hi",
        )
        command = await app.cron_service.create(
            description="backup",
            spec="@every 60",
            wake_channel="web",
            wake_thread="web:a",
            command="ls",
        )

        resp = await client.post(
            "/delete", json={"thread": "web:a", "keep_commands": True}
        )

        assert resp.status_code == 200
        assert [row.id for row in await app.cron_service.list_enabled()] == [command]
        assert await app.store.left_behind() == []
        assert ended_in_audit(app) == [(wake, "web:a")]


@pytest.mark.parametrize("answer", ["no", "yes"])
async def test_the_session_tools_delete_cards_the_schedules_it_would_end(
    tmp_path: Path, sock_path: Path, answer: str
) -> None:
    delete = {"action": "delete", "thread_key": "web:a"}
    provider = FakeProvider(
        [tool_turn("session", delete), text_turn("asked"), text_turn("done")]
    )
    async with web_cockpit(tmp_path, sock_path, provider) as (app, client, frames):
        await app.store.ensure_session("web:a", "web")
        schedule = await app.cron_service.create(
            description="brief",
            spec="@every 60",
            wake_channel="web",
            wake_thread="web:a",
            prompt="say hi",
        )
        await web_send(client, "delete it")
        [card] = [f for f in await next_reply(frames) if f["type"] == "approval"]
        assert f"#{schedule} [@every 60] brief -> wakes web:a" in card["question"]
        assert len(await app.cron_service.list_enabled()) == 1

        resp = await client.post("/approve", json={"id": 1, "answer": answer})
        assert resp.status_code == 200
        await next_reply(frames)

        kept = answer == "no"
        assert (await app.store.channel("web:a") is not None) == kept
        assert len(await app.cron_service.list_enabled()) == int(kept)
        assert ended_in_audit(app) == ([] if kept else [(schedule, "web:a")])


@pytest.mark.parametrize("answer", ["no", "yes"])
async def test_the_session_tools_keep_commands_ends_only_the_wake_once_approved(
    tmp_path: Path, sock_path: Path, answer: str
) -> None:
    delete = {"action": "delete", "thread_key": "web:a", "keep_commands": True}
    provider = FakeProvider(
        [tool_turn("session", delete), text_turn("asked"), text_turn("done")]
    )
    async with web_cockpit(tmp_path, sock_path, provider) as (app, client, frames):
        await app.store.ensure_session("web:a", "web")
        wake = await app.cron_service.create(
            description="brief",
            spec="@every 60",
            wake_channel="web",
            wake_thread="web:a",
            prompt="say hi",
        )
        command = await app.cron_service.create(
            description="backup",
            spec="@every 60",
            wake_channel="web",
            wake_thread="web:a",
            command="ls",
        )
        await web_send(client, "delete it")
        [card] = [f for f in await next_reply(frames) if f["type"] == "approval"]
        assert f"#{wake} [@every 60] brief -> wakes web:a" in card["question"]
        assert f"#{command} [@every 60] backup -> runs `ls`" in card["question"]
        assert "scheduled commands stay" in card["question"]

        resp = await client.post("/approve", json={"id": 1, "answer": answer})
        assert resp.status_code == 200
        await next_reply(frames)

        approved = answer == "yes"
        assert (await app.store.channel("web:a") is None) == approved
        remaining = [row.id for row in await app.cron_service.list_enabled()]
        assert remaining == ([command] if approved else [wake, command])
        assert ended_in_audit(app) == ([(wake, "web:a")] if approved else [])


@pytest.mark.parametrize("listed", [0, 1])
async def test_an_approved_delete_is_refused_when_its_card_misses_a_schedule(
    tmp_path: Path, sock_path: Path, listed: int
) -> None:
    delete = {"action": "delete", "thread_key": "web:a"}
    provider = FakeProvider(
        [tool_turn("session", delete), text_turn("asked"), text_turn("done")]
    )
    async with web_cockpit(tmp_path, sock_path, provider) as (app, client, frames):
        await app.store.ensure_session("web:a", "web")

        async def add_command() -> None:
            await app.cron_service.create(
                description="backup",
                spec="@every 60",
                wake_channel="web",
                wake_thread="web:a",
                command="ls",
            )

        for _ in range(listed):
            await add_command()
        await web_send(client, "delete it")
        [card] = [f for f in await next_reply(frames) if f["type"] == "approval"]
        assert card["question"].count("backup") == listed
        await add_command()

        resp = await client.post("/approve", json={"id": 1, "answer": "yes"})
        assert resp.status_code == 200
        await next_reply(frames)

        assert SCHEDULES_CHANGED in json.dumps(provider.calls[-1])
        assert await app.store.channel("web:a") == "web"
        assert len(await app.cron_service.list_enabled()) == listed + 1


async def test_an_approved_delete_is_refused_when_a_carded_id_went_to_a_new_schedule(
    tmp_path: Path, sock_path: Path
) -> None:
    delete = {"action": "delete", "thread_key": "web:a"}
    provider = FakeProvider(
        [tool_turn("session", delete), text_turn("asked"), text_turn("done")]
    )
    async with web_cockpit(tmp_path, sock_path, provider) as (app, client, frames):
        await app.store.ensure_session("web:a", "web")

        async def add(command: str) -> int:
            return await app.cron_service.create(
                description="backup",
                spec="@every 60",
                wake_channel="web",
                wake_thread="web:a",
                command=command,
            )

        old = await add("ls")
        await web_send(client, "delete it")
        [card] = [f for f in await next_reply(frames) if f["type"] == "approval"]
        assert "runs `ls`" in card["question"]
        await app.cron_service.delete(old)
        assert await add("rm notes") == old  # sqlite hands the id out again

        resp = await client.post("/approve", json={"id": 1, "answer": "yes"})
        assert resp.status_code == 200
        await next_reply(frames)

        assert SCHEDULES_CHANGED in json.dumps(provider.calls[-1])
        assert await app.store.channel("web:a") == "web"
        left = await app.cron_service.list_enabled()
        assert [row.command for row in left] == ["rm notes"]
