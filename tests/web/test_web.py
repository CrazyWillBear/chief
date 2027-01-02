"""Web UI: auth, chat send, SSE frames, monitor list."""

import asyncio
import json
from collections.abc import Mapping
from pathlib import Path
from typing import Any

import httpx
import pytest
from sqlalchemy.ext.asyncio import AsyncEngine
from starlette.applications import Starlette

from chief.adapters.base import HandleMessage, Inject, Message, Requeue, SendNow
from chief.agent.manager import SessionManager
from chief.agent.tool_sets import ToolSets
from chief.approvals import Answer, Approval, ApprovalBroker, Card
from chief.audit import AuditLog
from chief.bus import EventBus
from chief.classifier_models import ClassifierModels
from chief.classifiers import Classifier, ClassifierRegistry
from chief.config import load_config
from chief.config.schema import ToolProfile
from chief.contacts import Roster
from chief.home import chief_home, code_dir, instance_id
from chief.hub import ObserverHub
from chief.mcpclient.oauth import OAuthBroker
from chief.monitors.service import MonitorService
from chief.persistence.db import make_session_factory
from chief.persistence.session_dirs import session_dir
from chief.persistence.session_files import SessionFiles
from chief.persistence.squads import SquadStore
from chief.persistence.store import MessageStore
from chief.policy import COARSE, DEFAULT_CHANNEL_DEFAULTS, RICH, Audience
from chief.provider.base import NOTE_PREFIX
from chief.session_status import Board, SessionStatuses
from chief.squads.changes import ChangeLock, HeldSquads
from chief.subagents import AgentRegistry
from chief.tools import ToolRegistry
from chief.web.adapter import WebAdapter
from chief.web.app import build_web_app
from chief.web.assets import STYLES, read
from chief.web.auth import Auth
from chief.web.chat_names import ChatNames
from chief.web.classifier_page import ClassifierPage
from chief.web.classifier_routes import build_classifier_routes
from chief.web.classifier_view import ClassifierView
from chief.web.permission_group_routes import build_permission_group_routes
from chief.web.permission_groups import PermissionGroups
from chief.web.settings_routes import build_settings_routes
from chief.web.settings_view import SettingsView
from chief.web.view import SHORTENED_LINE, render_transcript
from tests.adapters.test_imessage import FakeStore
from tests.agent.test_loop import echo_registry
from tests.agent.test_session import noop_delta
from tests.fakes import (
    FakeProvider,
    bad_stream_policies,
    store_stream_policy,
    text_turn,
    tool_turn,
)
from tests.node_js import needs_node, run_js
from tests.subagents.test_subagent_instructions import make_pool

HANDLED: list[Message] = []
# Messages offered mid-turn; INJECT_TAKES decides whether the "turn" takes them.
INJECTED: list[Message] = []
INJECT_TAKES = [True]


async def _idle() -> Board:
    return Board([], [], frozenset(), frozenset())


async def handle(message: Message) -> None:
    HANDLED.append(message)


async def inject(message: Message, requeue: Requeue) -> bool:
    INJECTED.append(message)
    return INJECT_TAKES[0]


def send_now(thread_key: str, text: str) -> bool:
    return (thread_key, text) == ("web:main", "waiting")


async def _no_wake(message: Message) -> None:
    raise AssertionError("unexpected wake")


async def no_squads_moved(squad_keys: set[str]) -> None:
    pass


def _palette() -> list[str]:
    return ["/help", "/model", "/monitors"]


def _tool_names() -> list[str]:
    return ["read_file", "shell", "mcp_google_list_events"]


def _tool_servers() -> dict[str, str]:
    return {"mcp_google_list_events": "google"}


WebParts = tuple[
    httpx.AsyncClient,
    WebAdapter,
    MonitorService,
    MessageStore,
    SessionManager,
    ObserverHub,
    ApprovalBroker,
]


def build_app(
    engine: AsyncEngine,
    oauth: OAuthBroker | None = None,
    handle: HandleMessage = handle,
    inject: Inject = inject,
    send_now: SendNow = send_now,
    files: SessionFiles | None = None,
    audience: Audience = lambda _channel, _thread: True,
    profiles: Mapping[str, ToolProfile] | None = None,
    root: Path = Path("no-instance"),
    chat_names: ChatNames | None = None,
    squad_lock: ChangeLock | None = None,
    opt_in: tuple[str, ...] = (),
    walled: bool = True,
) -> tuple[Starlette, WebParts]:
    """Build the web app over real core services, plus a client for it.

    ``root`` holds the ``config.yaml`` and ``agents/`` of the permission groups page.
    """
    hub = ObserverHub()
    adapter = WebAdapter(hub)
    factory = make_session_factory(engine)
    monitors = MonitorService(
        factory,
        EventBus(),
        _no_wake,
        Classifier(
            FakeProvider([]), ClassifierRegistry(code_dir() / "core-classifiers"), "m"
        ),
    )
    store = MessageStore(factory)
    files, servers = files or SessionFiles(), _tool_servers()
    tool_sets = ToolSets(files, profiles, servers, opt_in=opt_in)
    manager = SessionManager(
        provider=FakeProvider([]),
        tools_factory=lambda thread, channel: ToolRegistry(),
        store=store,
        default_model="default-model",
        system_prompt="s",
        max_concurrent=4,
        files=files,
        tool_sets=tool_sets,
    )
    manager.mcp.opt_in.update(name for name in servers if servers[name] in opt_in)
    approvals = ApprovalBroker()
    statuses = SessionStatuses(_idle, store.error_of, store.set_error, hub.broadcast)
    audit = AuditLog(root / "audit.jsonl")
    config = load_config(root / "config.yaml")
    settings = Classifier(
        FakeProvider([]),
        ClassifierRegistry(root / "classifiers"),
        "m",
        models=ClassifierModels(config.models, config.classifiers),
        audit=audit,
    )
    view = ClassifierView(
        settings,
        config,
        root / "classifiers",
        root / "config.yaml",
        Path(__file__).resolve().parents[2],
        root / "cloned",
        root / "installed.yaml",
        lambda: "default-model",
    )
    groups = PermissionGroups(
        tool_sets,
        manager.files,
        AgentRegistry(root / "agents"),
        make_pool(root, FakeProvider([]), lambda: ""),
        _tool_names,
        _tool_servers(),
        root / "config.yaml",
    )
    squads = HeldSquads(SquadStore(factory), squad_lock or ChangeLock(no_squads_moved))
    app = build_web_app(
        Auth("hunter2"),
        adapter,
        hub,
        handle,
        inject,
        send_now,
        lambda _channel: True,  # these tests send to imessage and cli too
        monitors,
        store,
        _palette,
        manager,
        approvals,
        DEFAULT_CHANNEL_DEFAULTS,
        ("+15550009999",),
        statuses,
        oauth,
        settings_routes=[
            *build_settings_routes(
                manager,
                tool_sets,
                SettingsView(
                    manager,
                    tool_sets,
                    _tool_names,
                    _tool_servers(),
                    audience,
                    walled=walled,
                ),
                _tool_names,
                frozenset({"fast"}),
            ),
            *build_permission_group_routes(groups, manager, audience, squads),
            *build_classifier_routes(
                view,
                ClassifierPage(view, settings, audit, audience),
                audit,
                monitors,
            ),
        ],
        chat_names=chat_names,
    )
    client = httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://web"
    )
    return app, (client, adapter, monitors, store, manager, hub, approvals)


@pytest.fixture
def web(engine: AsyncEngine) -> WebParts:
    HANDLED.clear()
    INJECTED.clear()
    INJECT_TAKES[0] = True
    return build_app(engine)[1]


async def login(client: httpx.AsyncClient) -> None:
    response = await client.post("/login", data={"password": "hunter2"})
    assert response.status_code == 303
    client.cookies.update(response.cookies)


async def test_unauthed_root_shows_login(web: WebParts) -> None:
    client, *_ = web
    response = await client.get("/")
    assert 'action="/login"' in response.text


async def test_wrong_password_is_rejected(web: WebParts) -> None:
    client, *_ = web
    response = await client.post("/login", data={"password": "nope"})
    assert response.status_code == 401
    assert "Wrong password" in response.text


async def test_the_page_says_which_instance_it_serves_before_any_login(
    web: WebParts,
) -> None:
    """`chief status` and the installer ask, to tell two chiefs on a machine apart."""
    client, *_ = web
    response = await client.get("/instance")
    assert (response.status_code, response.text) == (200, instance_id(chief_home()))


async def test_login_then_chat_page(web: WebParts) -> None:
    client, *_ = web
    await login(client)
    response = await client.get("/")
    assert "Message chief" in response.text


async def test_send_requires_auth(web: WebParts) -> None:
    client, *_ = web
    response = await client.post("/send", json={"thread": "main", "text": "hi"})
    assert response.status_code == 401
    assert HANDLED == []


async def test_send_dispatches_an_owner_message(web: WebParts) -> None:
    client, *_ = web
    await login(client)
    response = await client.post("/send", json={"thread": "web:main", "text": "hi"})
    assert response.status_code == 202
    await asyncio.sleep(0)  # let the dispatched task run
    assert len(HANDLED) == 1
    message = HANDLED[0]
    assert message.channel == "web"
    assert message.sender == "owner"
    assert message.thread_key == "web:main"
    assert message.text == "hi"


async def test_a_chat_name_too_long_to_store_is_refused(web: WebParts) -> None:
    client, *_ = web
    await login(client)
    body = {"thread": "web:" + "会" * 40, "text": "hi"}
    response = await client.post("/send", json=body)
    assert response.status_code == 400
    await asyncio.sleep(0)
    assert HANDLED == []


async def test_a_new_chats_name_is_stored_without_extra_spaces(
    web: WebParts,
) -> None:
    client, _, _, store, _, _, _ = web
    await store.ensure_session("cli:my job", "cli")
    await store.ensure_session("web:old  name ", "web")
    await login(client)
    # A new one, one that is there once tidied, one stored with its spaces, a blank.
    for thread in (" web:my  chat ", "cli:my  job", "web:old  name ", "  "):
        response = await client.post("/send", json={"thread": thread, "text": "hi"})
        assert response.status_code == 202
    await asyncio.sleep(0)
    assert [(m.thread_key, m.channel) for m in HANDLED] == [
        ("web:my chat", "web"),
        ("cli:my job", "cli"),
        ("web:old  name ", "web"),
        ("web:main", "web"),
    ]


async def test_plain_send_queues_and_never_injects(web: WebParts) -> None:
    client, *_ = web
    await login(client)
    response = await client.post("/send", json={"thread": "web:main", "text": "hi"})
    assert response.text == "queued"
    await asyncio.sleep(0)
    assert INJECTED == []
    assert [m.text for m in HANDLED] == ["hi"]


async def test_interrupt_send_offers_the_message_to_the_running_turn(
    web: WebParts,
) -> None:
    client, *_ = web
    await login(client)
    response = await client.post(
        "/send", json={"thread": "web:main", "text": "stop", "interrupt": True}
    )
    assert response.status_code == 202
    assert response.text == "injected"
    await asyncio.sleep(0)
    assert [m.text for m in INJECTED] == ["stop"]
    assert HANDLED == []  # the running turn took it — no second turn


async def test_send_now_moves_a_queued_message_into_the_running_turn(
    web: WebParts,
) -> None:
    client, *_ = web
    body = {"thread": "web:main", "text": "waiting"}
    assert (await client.post("/send/now", json=body)).status_code == 401
    await login(client)
    response = await client.post("/send/now", json=body)
    assert (response.status_code, response.text) == (202, "injected")
    # A turn has it by now: nothing is sent twice.
    response = await client.post("/send/now", json={**body, "text": "gone"})
    assert response.status_code == 409
    assert HANDLED == INJECTED == []


async def test_interrupt_send_on_an_idle_thread_runs_a_normal_turn(
    web: WebParts,
) -> None:
    INJECT_TAKES[0] = False
    client, *_ = web
    await login(client)
    response = await client.post(
        "/send", json={"thread": "web:main", "text": "hi", "interrupt": True}
    )
    assert response.text == "queued"
    await asyncio.sleep(0)
    assert [m.text for m in HANDLED] == ["hi"]


async def test_send_while_a_card_is_pending_queues_and_leaves_it_open(
    web: WebParts,
) -> None:
    """A card is answered by its buttons, never by chat text."""
    client, _, _, _, _, _, approvals = web
    card = await approvals.park("web:main", lambda n: "ok?", _noop_send)
    await login(client)
    response = await client.post("/send", json={"thread": "web:main", "text": "yes"})
    assert response.text == "queued"
    await asyncio.sleep(0)
    assert [m.text for m in HANDLED] == ["yes"]
    assert approvals.pending("web:main") == [card]


async def test_send_on_a_cli_thread_while_a_card_is_pending_leaves_it_open(
    web: WebParts,
) -> None:
    """Cockpit text runs on the thread's own channel, yet still answers no card."""
    client, _, _, store, _, _, approvals = web
    await store.ensure_session("cli:t", "cli")
    card = await approvals.park("cli:t", lambda n: "ok?", _noop_send)
    await login(client)
    response = await client.post("/send", json={"thread": "cli:t", "text": "yes"})
    assert response.text == "queued"
    await asyncio.sleep(0)
    [message] = HANDLED
    assert (message.channel, message.from_cockpit) == ("cli", True)
    assert approvals.pending("cli:t") == [card]


async def test_slash_command_send_says_command_and_never_injects(
    web: WebParts,
) -> None:
    client, *_ = web
    await login(client)
    response = await client.post(
        "/send", json={"thread": "web:main", "text": "/model", "interrupt": True}
    )
    assert response.text == "command"
    await asyncio.sleep(0)
    assert INJECTED == []
    assert [m.text for m in HANDLED] == ["/model"]


async def test_send_omitted_thread_defaults_to_web_main(web: WebParts) -> None:
    client, *_ = web
    await login(client)
    response = await client.post("/send", json={"text": "hi"})
    assert response.status_code == 202
    await asyncio.sleep(0)
    assert HANDLED[0].channel == "web"
    assert HANDLED[0].thread_key == "web:main"


async def test_send_routes_to_the_threads_real_channel(web: WebParts) -> None:
    """A non-web thread keeps its real key and its origin channel (resolved from
    the store), so the turn's reply exits on that channel — not a web buffer."""
    client, _adapter, _monitors, store, _, _, _ = web
    await store.ensure_session("+15551234567", "imessage")
    await login(client)
    response = await client.post(
        "/send", json={"thread": "+15551234567", "text": "on my way"}
    )
    assert response.status_code == 202
    await asyncio.sleep(0)
    message = HANDLED[0]
    assert message.channel == "imessage"
    assert message.thread_key == "+15551234567"  # no web: prefix
    assert message.sender == "owner"


async def test_send_refuses_a_group_thread(web: WebParts) -> None:
    """Groups have no core send path (imsg only); the cockpit keeps them view-
    only, and the route refuses a send rather than run an undeliverable turn."""
    client, _adapter, _monitors, store, _, _, _ = web
    group = "3f2a1b0c9d8e7f6a5b4c3d2e1f0a9b8c"
    await store.ensure_session(group, "imessage")
    await login(client)
    response = await client.post("/send", json={"thread": group, "text": "hey all"})
    assert response.status_code == 400
    await asyncio.sleep(0)
    assert HANDLED == []


async def test_sessions_marks_only_a_non_owner_audience_guarded(
    web: WebParts,
) -> None:
    """send_guard is True only for a deliverable non-owner thread (external 1:1
    iMessage). The owner's 1:1, a cli thread, and web buffers are owner-only."""
    client, _adapter, _monitors, store, _, _, _ = web
    await store.ensure_session("+15551234567", "imessage")  # external peer
    await store.ensure_session("+15550009999", "imessage")  # the owner
    await store.ensure_session("cli:t", "cli")
    await store.ensure_session("web:main", "web")
    await login(client)
    rows = (await client.get("/sessions")).json()
    guard = {r["thread"]: r["send_guard"] for r in rows}
    assert guard == {
        "+15551234567": True,
        "+15550009999": False,
        "cli:t": False,
        "web:main": False,
    }


async def test_adapter_broadcasts_frames_to_listeners() -> None:
    """A web-origin turn streams its delta/final to the browser via the hub —
    to the client watching that thread, not every connected one."""
    hub = ObserverHub()
    adapter = WebAdapter(hub)
    queue = hub.listen("web:main")
    await adapter.send_delta("web:main", "he")
    await adapter.send("web:main", "hello")
    delta = queue.get_nowait()
    final = queue.get_nowait()
    assert delta == {"type": "delta", "thread": "web:main", "text": "he"}
    assert final == {"type": "final", "thread": "web:main", "text": "hello"}
    hub.drop(queue)
    await adapter.send("web:main", "gone")
    assert queue.empty()


async def test_hub_tick_broadcasts_to_listeners() -> None:
    """A coarse tick reaches every hub listener (the non-web observation path)."""
    hub = ObserverHub()
    queue = hub.listen()
    hub.tick("cli:t", "cli")
    assert queue.get_nowait() == {
        "type": "tick",
        "thread": "cli:t",
        "channel": "cli",
    }


async def test_events_requires_auth(web: WebParts) -> None:
    client, *_ = web
    response = await client.get("/events")
    assert response.status_code == 401


async def test_events_streams_a_tick_to_a_connected_client(web: WebParts) -> None:
    """The central mechanism end to end: an authed browser holding GET /events
    receives a hub tick as a real SSE `data:` frame — the leg the socket-side
    acceptance test can't exercise. (ASGITransport buffers the body, so the
    feeder closes the stream after the tick to let the response complete.)"""
    client, _, _, _, _, hub, _ = web
    await login(client)

    async def feed() -> None:
        while not hub._watchers:  # wait until the route registers its listener
            await asyncio.sleep(0)
        hub.tick("cli:home", "cli")
        hub.close()

    feeder = asyncio.create_task(feed())
    try:
        async with client.stream("GET", "/events") as response:
            assert response.status_code == 200
            frames = [
                json.loads(line.removeprefix("data: "))
                async for line in response.aiter_lines()
                if line.startswith("data: ")
            ]
    finally:
        await feeder
    assert frames == [
        {"type": "tick", "thread": "cli:home", "channel": "cli"},
    ]


async def test_events_thread_param_subscribes_to_that_thread(
    web: WebParts,
) -> None:
    """The client-facing join: GET /events?thread= must feed the param straight
    into hub.listen(thread) so a rich to_watchers frame for that thread reaches
    this client. A param-name mismatch between the JS and the route would leave
    the listener on the coarse (None) subscription — the rich frame would never
    arrive and this assertion would fail (not hang: the hub close ends it)."""
    client, _, _, _, _, hub, _ = web
    await login(client)

    async def feed() -> None:
        while not hub._watchers:  # wait until the route registers its listener
            await asyncio.sleep(0)
        hub.to_watchers(
            "cli:home", {"type": "final", "thread": "cli:home", "text": "done"}
        )
        hub.close()

    feeder = asyncio.create_task(feed())
    try:
        async with client.stream("GET", "/events?thread=cli:home") as response:
            assert response.status_code == 200
            frames = [
                json.loads(line.removeprefix("data: "))
                async for line in response.aiter_lines()
                if line.startswith("data: ")
            ]
    finally:
        await feeder
    assert frames == [
        {"type": "status", "thread": "cli:home", "busy": False},
        {"type": "final", "thread": "cli:home", "text": "done"},
    ]


async def test_a_quiet_stream_keeps_beating_with_the_threads_busy_state(
    web: WebParts, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A silent socket is how a client tells a dead stream from an idle one."""
    client, _, _, _, manager, hub, _ = web
    await login(client)
    session = await manager.get_or_create("web:main", "web")
    monkeypatch.setattr("chief.web.live.HEARTBEAT_SECONDS", 0.01)

    async def feed() -> None:
        while not hub._watchers:
            await asyncio.sleep(0)
        async with session.lock:
            await asyncio.sleep(0.05)
            hub.close()

    feeder = asyncio.create_task(feed())
    response = await client.get("/events?thread=web:main")
    await feeder
    beats = [
        json.loads(line.removeprefix("data: "))["busy"]
        for line in response.text.splitlines()
        if line
    ]
    assert beats[:2] == [False, True]


async def _noop_send(_: Card) -> None:
    return None


async def test_approve_requires_auth(web: WebParts) -> None:
    client, *_ = web
    response = await client.post("/approve", json={"id": 1, "answer": "yes"})
    assert response.status_code == 401


async def test_approve_resolves_the_broker_like_an_origin_channel_answer(
    web: WebParts,
) -> None:
    """Answering from the dashboard unblocks the same pending card an
    origin-channel typed reply would — the identical broker, the identical
    Approval verdict (#267 AC1/AC2's central mechanism)."""
    client, _, _, _, _, _, approvals = web
    await login(client)

    card = asyncio.create_task(
        approvals.ask("cli:t", "approve rm_rf? yes/no", _noop_send)
    )
    await asyncio.sleep(0.01)
    response = await client.post("/approve", json={"id": 1, "answer": "yes"})
    assert response.status_code == 200
    assert await card is Approval.ONCE


async def test_approve_forwards_the_deny_reason(web: WebParts) -> None:
    client, _, _, _, _, _, approvals = web
    await login(client)
    card = await approvals.park("cli:t", lambda n: "ok?", _noop_send)
    response = await client.post(
        "/approve", json={"id": card.id, "answer": "no", "reason": "not today"}
    )
    assert response.status_code == 200
    assert await card.future == Answer(Approval.DENY, "not today")


async def test_approve_racing_answers_only_one_resolves(web: WebParts) -> None:
    """Two answers race for the same card; exactly one resolves — the other is
    a no-op, never a second resolution (#267 AC3)."""
    client, _, _, _, _, _, approvals = web
    await login(client)

    card = asyncio.create_task(approvals.ask("cli:t", "ok?", _noop_send))
    await asyncio.sleep(0.01)
    first = await client.post("/approve", json={"id": 1, "answer": "yes"})
    second = await client.post("/approve", json={"id": 1, "answer": "no"})
    assert first.status_code == 200
    assert second.status_code == 409
    assert await card is Approval.ONCE  # the winning (first) answer stands


@pytest.mark.parametrize(
    "body", [{"id": 99, "answer": "yes"}, {"answer": "yes"}, {"id": "1"}]
)
async def test_approve_of_an_unknown_or_missing_card_is_a_409(
    web: WebParts, body: dict[str, object]
) -> None:
    client, _, _, _, _, _, approvals = web
    await login(client)
    card = await approvals.park("cli:t", lambda n: "ok?", _noop_send)
    response = await client.post("/approve", json=body)
    assert response.status_code == 409
    assert approvals.pending("cli:t") == [card]


async def test_events_replays_every_open_card_to_a_late_joiner(
    web: WebParts,
) -> None:
    """A watched thread shows its open cards instead of stalling silently —
    even for a client that connects after they were raised (#267 AC4)."""
    client, _, _, _, _, hub, approvals = web
    await login(client)
    await approvals.park("cli:home", lambda n: "approve rm_rf?", _noop_send)
    await approvals.park("cli:home", lambda n: "approve dd?", _noop_send)

    async def feed() -> None:
        while not hub._watchers:  # wait until the route registers its listener
            await asyncio.sleep(0)
        hub.close()

    feeder = asyncio.create_task(feed())
    try:
        async with client.stream("GET", "/events?thread=cli:home") as response:
            assert response.status_code == 200
            frames = [
                json.loads(line.removeprefix("data: "))
                async for line in response.aiter_lines()
                if line.startswith("data: ")
            ]
    finally:
        await feeder
    assert frames[1:] == [
        {
            "type": "approval",
            "thread": "cli:home",
            "id": card_id,
            "question": question,
        }
        for card_id, question in ((1, "approve rm_rf?"), (2, "approve dd?"))
    ]


async def test_monitor_list_route(web: WebParts) -> None:
    client, _, monitors, _store, _, _, _ = web
    await login(client)
    assert (await client.get("/monitors")).text == "none"
    await monitors.create(
        description="urgent watcher",
        watch_channel="cli",
        wake_channel="cli",
        wake_thread="cli:t",
        predicate={"kind": "code", "field": "text", "pattern": "x"},
    )
    assert "urgent watcher" in (await client.get("/monitors")).text


async def test_sessions_requires_auth(web: WebParts) -> None:
    client, *_ = web
    assert (await client.get("/sessions")).status_code == 401


async def test_sessions_rows_carry_each_chats_status_and_reason(
    web: WebParts,
) -> None:
    client, _, _, store, _, _, _ = web
    await login(client)
    await store.ensure_session("web:main", "web")
    await store.set_error("web:main", "error: proxy down")

    rows = {r["thread"]: r for r in (await client.get("/sessions")).json()}
    assert (rows["web:main"]["status"], rows["web:main"]["reason"]) == (
        "error",
        "error: proxy down",
    )


async def test_sessions_lists_threads_with_metadata(web: WebParts) -> None:
    client, _, _, store, _, _, _ = web
    await login(client)
    await store.ensure_session("web:main", "web")
    await store.append("web:main", [{"role": "user", "content": "hi"}])
    await store.ensure_session("imessage:+1", "imessage")

    data = (await client.get("/sessions")).json()
    by_thread = {s["thread"]: s for s in data}
    assert by_thread["web:main"]["channel"] == "web"
    assert by_thread["web:main"]["count"] == 1
    assert by_thread["imessage:+1"]["channel"] == "imessage"


async def test_sessions_names_imessage_chats_and_leaves_web_chats_alone(
    engine: AsyncEngine, tmp_path: Path
) -> None:
    db = FakeStore(tmp_path / "chat.db")
    db.add_group("chat123456789", "Family", ["+15551234567"])
    contacts = tmp_path / "contacts.yaml"
    contacts.write_text('"+15551234567": Ana\n')
    _, (client, _, _, store, manager, *_) = build_app(
        engine,
        files=SessionFiles(tmp_path),
        chat_names=ChatNames([db.path], Roster(contacts)),
    )
    await login(client)
    await store.ensure_session("web:main", "web")
    await store.ensure_session("chat123456789", "imessage")
    await store.ensure_session("+15551234567", "imessage")
    await store.ensure_session("+15559999999", "imessage")

    rows = {r["thread"]: r for r in (await client.get("/sessions")).json()}
    assert rows["chat123456789"]["name"] == "Group: Family"
    assert rows["+15551234567"]["name"] == "Ana"
    assert "name" not in rows["+15559999999"]
    assert "name" not in rows["web:main"]

    manager.files.set("+15551234567", "name", "Ana (work)")
    rows = {r["thread"]: r for r in (await client.get("/sessions")).json()}
    assert rows["+15551234567"]["name"] == "Ana (work)"  # the owner's name wins


async def test_sessions_still_answers_when_messages_is_unreadable(
    engine: AsyncEngine, tmp_path: Path
) -> None:
    contacts = tmp_path / "contacts.yaml"
    contacts.write_text('"+15551234567": Ana\n')
    _, (client, _, _, store, *_) = build_app(
        engine, chat_names=ChatNames([tmp_path / "missing.db"], Roster(contacts))
    )
    await login(client)
    await store.ensure_session("chat123456789", "imessage")
    await store.ensure_session("+15551234567", "imessage")

    response = await client.get("/sessions")
    assert response.status_code == 200
    rows = {r["thread"]: r for r in response.json()}
    assert rows["+15551234567"]["name"] == "Ana"
    assert "name" not in rows["chat123456789"]


async def test_history_renders_owner_and_chief_rows(web: WebParts) -> None:
    client, _, _, store, _, _, _ = web
    await login(client)
    await store.ensure_session("web:main", "web")
    await store.append(
        "web:main",
        [
            {"role": "system", "content": "prompt"},
            {"role": "user", "content": "hi"},
            {
                "role": "assistant",
                "content": [
                    {"type": "text", "text": "hello"},
                    {"type": "tool_use", "id": "1", "name": "x", "input": {}},
                ],
            },
        ],
    )
    rows = (await client.get("/history?thread=web:main")).json()
    assert rows == [
        {"role": "owner", "text": "hi"},
        {"role": "chief", "text": "hello"},
    ]


async def test_history_without_thread_is_empty(web: WebParts) -> None:
    client, *_ = web
    await login(client)
    assert (await client.get("/history")).json() == []


NOTE = {"role": "system", "content": NOTE_PREFIX + "the summary"}


def talk(count: int, start: int = 0) -> list[dict[str, str]]:
    """Alternating owner and chief messages, each named by its index."""
    return [
        {"role": "user" if i % 2 == 0 else "assistant", "content": f"m{i}"}
        for i in range(start, start + count)
    ]


def test_a_compaction_note_is_a_line_and_a_legacy_head_note_is_not() -> None:
    owner = {"role": "user", "content": "hi"}
    assert render_transcript([NOTE, owner]) == [{"role": "owner", "text": "hi"}]
    assert render_transcript([NOTE, owner], older=7) == [
        {
            "role": "shortened",
            "text": SHORTENED_LINE,
            "summary": "the summary",
            "id": 7,
        },
        {"role": "owner", "text": "hi"},
    ]
    assert render_transcript([owner, NOTE, owner], older=3) == [
        {"role": "owner", "text": "hi"},
        {"role": "shortened", "text": SHORTENED_LINE, "summary": "the summary"},
        {"role": "owner", "text": "hi"},
    ]


async def test_history_opens_with_the_shortened_line_when_rows_above_are_folded(
    web: WebParts,
) -> None:
    client, _, _, store, _, _, _ = web
    await login(client)
    await store.ensure_session("web:main", "web")
    await store.append("web:main", talk(6))
    await store.shorten("web:main", [NOTE, *talk(2, start=4)], tail=2)
    shown = await store.shown("web:main")
    rows = (await client.get("/history?thread=web:main")).json()
    assert rows == [
        {
            "role": "shortened",
            "text": SHORTENED_LINE,
            "summary": "the summary",
            "id": shown.first_id,
        },
        {"role": "owner", "text": "m4"},
        {"role": "chief", "text": "m5"},
    ]


async def test_a_trimmed_step_loads_in_full_and_shows_once(web: WebParts) -> None:
    client, _, _, store, _, _, _ = web
    await login(client)
    await store.ensure_session("web:main", "web")

    def step(text: str) -> list[dict[str, Any]]:
        function = {"name": "shell", "arguments": json.dumps({"command": text})}
        call = {"id": "c1", "type": "function", "function": function}
        return [
            {"role": "assistant", "content": None, "tool_calls": [call]},
            {"role": "tool", "tool_call_id": "c1", "content": text},
        ]

    await store.append("web:main", [*talk(2), *step("the whole text")])
    await store.shorten("web:main", [NOTE, *step("the..text")], tail=2)

    rows = (await client.get("/history?thread=web:main")).json()
    assert [row["role"] for row in rows] == ["shortened", "tool"]
    loaded = (await client.get("/history/tool?thread=web:main&call_id=c1")).json()
    assert loaded["args"] == {"command": "the whole text"}
    assert loaded["result"] == "the whole text"


async def test_history_of_a_legacy_shortened_chat_shows_no_line(web: WebParts) -> None:
    client, _, _, store, _, _, _ = web
    await login(client)
    await store.ensure_session("web:main", "web")
    await store.append("web:main", [NOTE, *talk(2)])
    rows = (await client.get("/history?thread=web:main")).json()
    assert rows == [{"role": "owner", "text": "m0"}, {"role": "chief", "text": "m1"}]


async def test_history_older_requires_auth(web: WebParts) -> None:
    client, *_ = web
    response = await client.get("/history/older?thread=web:main&before=5")
    assert response.status_code == 401


async def test_history_older_steps_back_to_the_first_folded_row(web: WebParts) -> None:
    client, _, _, store, _, _, _ = web
    await login(client)
    await store.ensure_session("web:main", "web")
    await store.append("web:main", talk(240))
    await store.shorten("web:main", [NOTE, *talk(10, start=230)], tail=10)
    rows = (await client.get("/history?thread=web:main")).json()
    assert rows[0]["role"] == "shortened"
    steps: list[list[dict[str, str]]] = []
    before: int | None = rows[0]["id"]
    while before is not None:
        page = (
            await client.get(f"/history/older?thread=web:main&before={before}")
        ).json()
        steps.append(page["rows"])
        before = page["before"]
    assert [len(step) for step in steps] == [100, 100, 30]
    older = [row["text"] for step in reversed(steps) for row in step]
    assert older == [f"m{i}" for i in range(230)]


async def test_history_older_rejects_ids_that_are_not_whole_numbers(
    web: WebParts,
) -> None:
    client, *_ = web
    await login(client)
    for query in (
        "",
        "before=abc",
        "before=-1",
        "before=5&since=x",
        "before=%C2%B2",  # a superscript digit: isdigit, but not an int
        "before=" + "9" * 30,  # too big for SQLite's integer
        "before=5&since=%C2%B2",
    ):
        response = await client.get(f"/history/older?thread=web:main&{query}")
        assert response.status_code == 400, query


def test_history_shows_stored_reasoning_as_a_thinking_row_before_its_step() -> None:
    rows = render_transcript(
        [
            {"role": "user", "content": "hi"},
            {
                "role": "assistant",
                "content": None,
                "reasoning": "check disk",
                "tool_calls": [{"id": "c1", "function": {"name": "bash"}}],
            },
            {"role": "tool", "tool_call_id": "c1", "content": "ok"},
            {"role": "assistant", "content": "fine", "reasoning": "  "},
        ]
    )
    assert rows == [
        {"role": "owner", "text": "hi"},
        {"role": "thinking", "text": "check disk"},
        {"role": "tool", "call_id": "c1", "name": "bash"},
        {"role": "chief", "text": "fine"},  # blank reasoning shows nothing
    ]


async def test_history_includes_collapsed_tool_rows(web: WebParts) -> None:
    """A tool call shows as a name + call-id row, interleaved in order — no
    args or result in the list payload (#261)."""
    client, _, _, store, _, _, _ = web
    await login(client)
    await store.ensure_session("web:main", "web")
    await store.append(
        "web:main",
        [
            {"role": "user", "content": "read that file"},
            {
                "role": "assistant",
                "content": None,
                "tool_calls": [
                    {
                        "id": "c1",
                        "type": "function",
                        "function": {"name": "read_file", "arguments": "{}"},
                    }
                ],
            },
            {"role": "tool", "tool_call_id": "c1", "content": "x" * 5_000_000},
            {"role": "assistant", "content": "done"},
        ],
    )
    response = await client.get("/history?thread=web:main")
    assert len(response.content) < 10_000  # the huge tool result never leaks in
    assert response.json() == [
        {"role": "owner", "text": "read that file"},
        {"role": "tool", "call_id": "c1", "name": "read_file"},
        {"role": "chief", "text": "done"},
    ]


async def test_history_tool_loads_a_call_that_was_folded(web: WebParts) -> None:
    client, _, _, store, _, _, _ = web
    await login(client)
    await store.ensure_session("web:main", "web")
    call = {
        "role": "assistant",
        "content": None,
        "tool_calls": [
            {
                "id": "c1",
                "type": "function",
                "function": {"name": "read_file", "arguments": '{"path": "/tmp/x"}'},
            }
        ],
    }
    kept = [{"role": "user", "content": "next"}, {"role": "assistant", "content": "ok"}]
    await store.append(
        "web:main",
        [
            {"role": "user", "content": "read it"},
            call,
            {"role": "tool", "tool_call_id": "c1", "content": "file contents"},
            *kept,
        ],
    )
    await store.shorten("web:main", [NOTE, *kept], tail=2)
    response = await client.get("/history/tool?thread=web:main&call_id=c1")
    assert response.json() == {
        "status": "ok",
        "name": "read_file",
        "args": {"path": "/tmp/x"},
        "result": "file contents",
    }


async def test_history_tool_requires_auth(web: WebParts) -> None:
    client, *_ = web
    response = await client.get("/history/tool?thread=web:main&call_id=c1")
    assert response.status_code == 401


async def test_history_tool_returns_args_and_result(web: WebParts) -> None:
    client, _, _, store, _, _, _ = web
    await login(client)
    await store.ensure_session("web:main", "web")
    await store.append(
        "web:main",
        [
            {
                "role": "assistant",
                "content": None,
                "tool_calls": [
                    {
                        "id": "c1",
                        "type": "function",
                        "function": {
                            "name": "read_file",
                            "arguments": '{"path": "/tmp/x"}',
                        },
                    }
                ],
            },
            {"role": "tool", "tool_call_id": "c1", "content": "file contents"},
        ],
    )
    response = await client.get("/history/tool?thread=web:main&call_id=c1")
    assert response.json() == {
        "status": "ok",
        "name": "read_file",
        "args": {"path": "/tmp/x"},
        "result": "file contents",
    }


async def stamped_turn(store: MessageStore) -> None:
    """One real session turn on ``web:main`` — the owner's text, a tool call and
    its result, a reply — over the store the web app reads. Run it under
    ``@pytest.mark.timestamps`` so the messages carry real arrival stamps."""
    manager = SessionManager(
        provider=FakeProvider(
            [tool_turn("echo", {"text": "hi"}, "c1"), text_turn("deployed")]
        ),
        tools_factory=lambda thread, channel: echo_registry(),
        store=store,
        default_model="m",
        system_prompt="s",
        max_concurrent=1,
        soul_reader=lambda: "",
        instructions_reader=lambda: "",
    )
    session = await manager.get_or_create("web:main", "web")
    await session.run_turn("deploy it", noop_delta, sender="owner")


@pytest.mark.timestamps
async def test_history_after_a_stamped_turn_shows_what_was_said(
    web: WebParts,
) -> None:
    """The stamp belongs to the model: history shows the owner's own words, and
    a tool call's full view is the same raw result its live preview showed."""
    client, _, _, store, _, _, _ = web
    await login(client)
    await stamped_turn(store)

    rows = (await client.get("/history?thread=web:main")).json()
    assert [r for r in rows if r["role"] in ("owner", "chief")] == [
        {"role": "owner", "text": "deploy it"},
        {"role": "chief", "text": "deployed"},
    ]
    loaded = (await client.get("/history/tool?thread=web:main&call_id=c1")).json()
    assert loaded["result"] == "echo: hi"


@pytest.mark.timestamps
@needs_node
async def test_a_stamped_turn_still_settles_the_pending_copy_the_cockpit_holds(
    web: WebParts,
) -> None:
    """The cockpit shows a sent message as pending until history has an owner
    row with the *same text* (``reconcilePending``). A stamp inside the stored
    text left a stale pending copy behind after a buffer switch or reconnect,
    so the owner resent."""
    client, _, _, store, _, _, _ = web
    await login(client)
    await stamped_turn(store)
    rows = (await client.get("/history?thread=web:main")).json()

    left = run_js(
        read("send_pending.js")
        + """
const owners = JSON.parse(require("fs").readFileSync(0, "utf8"));
const list = [{text: "deploy it", mode: "queued", seen: 0}];
reconcilePending(list, owners);
process.stdout.write(JSON.stringify(list));
""",
        stdin=json.dumps([r["text"] for r in rows if r["role"] == "owner"]),
    )

    assert left == []


async def test_history_ignores_a_coarse_stream_policy(web: WebParts) -> None:
    """AC5: a thread whose row carries an off/coarse policy still returns its
    tool rows from /history and a loadable result from /history/tool — the live
    stream policy never gates the persisted transcript."""
    client, _, _, store, _, _, _ = web
    await login(client)
    await store.ensure_session("web:main", "web")
    await store.set_stream_policy(
        "web:main", {"deltas": False, "tools": False, "results": "off"}
    )
    await store.append(
        "web:main",
        [
            {
                "role": "assistant",
                "content": None,
                "tool_calls": [
                    {
                        "id": "c1",
                        "type": "function",
                        "function": {"name": "read_file", "arguments": "{}"},
                    }
                ],
            },
            {"role": "tool", "tool_call_id": "c1", "content": "file contents"},
        ],
    )
    rows = (await client.get("/history?thread=web:main")).json()
    assert {"role": "tool", "call_id": "c1", "name": "read_file"} in rows
    loaded = (await client.get("/history/tool?thread=web:main&call_id=c1")).json()
    assert loaded["result"] == "file contents"


async def test_history_tool_pending_when_result_not_yet_committed(
    web: WebParts,
) -> None:
    """The call landed but its result hasn't — a real mid-turn snapshot, not
    a fake status (#261's central mechanism: real stored wire messages)."""
    client, _, _, store, _, _, _ = web
    await login(client)
    await store.ensure_session("web:main", "web")
    await store.append(
        "web:main",
        [
            {
                "role": "assistant",
                "content": None,
                "tool_calls": [
                    {
                        "id": "c1",
                        "type": "function",
                        "function": {"name": "shell", "arguments": "{}"},
                    }
                ],
            }
        ],
    )
    response = await client.get("/history/tool?thread=web:main&call_id=c1")
    assert response.json() == {"status": "pending"}


async def test_history_tool_pending_while_call_id_unwritten_and_thread_busy(
    web: WebParts,
) -> None:
    """The call id isn't in the store at all yet — the turn hasn't produced
    it — but the thread is mid-turn, so this is pending, not an error."""
    client, _, _, store, manager, _, _ = web
    await login(client)
    await store.ensure_session("web:main", "web")
    session = await manager.get_or_create("web:main", "web")
    async with session.lock:  # a turn holds this for its whole duration
        response = await client.get(
            "/history/tool?thread=web:main&call_id=never-committed"
        )
    assert response.json() == {"status": "pending"}


async def test_history_tool_compacted_when_call_id_is_gone(web: WebParts) -> None:
    client, _, _, store, _, _, _ = web
    await login(client)
    await store.ensure_session("web:main", "web")
    response = await client.get("/history/tool?thread=web:main&call_id=gone")
    assert response.json() == {"status": "compacted"}


async def test_commands_route_returns_palette(web: WebParts) -> None:
    client, *_ = web
    await login(client)
    assert (await client.get("/commands")).json() == ["/help", "/model", "/monitors"]


async def test_delete_requires_auth(web: WebParts) -> None:
    client, *_ = web
    response = await client.post("/delete", json={"thread": "web:scratch"})
    assert response.status_code == 401


async def test_delete_removes_a_scratch_buffer(web: WebParts) -> None:
    client, _, _, store, _, _, _ = web
    await login(client)
    await store.ensure_session("web:scratch", "web")
    await store.append("web:scratch", [{"role": "user", "content": "hi"}])

    response = await client.post("/delete", json={"thread": "web:scratch"})
    assert response.status_code == 200

    threads = {s["thread"] for s in await store.list_sessions()}
    assert "web:scratch" not in threads


async def test_delete_refuses_a_busy_buffer_with_409(web: WebParts) -> None:
    client, _, _, store, manager, _, _ = web
    await login(client)
    await store.ensure_session("web:scratch", "web")
    await store.append("web:scratch", [{"role": "user", "content": "hi"}])
    session = await manager.get_or_create("web:scratch", "web")
    async with session.lock:  # a turn holds this for its whole duration
        response = await client.post("/delete", json={"thread": "web:scratch"})
    assert response.status_code == 409
    threads = {s["thread"] for s in await store.list_sessions()}
    assert "web:scratch" in threads


@pytest.mark.parametrize("guarded", [True, False])
async def test_delete_refuses_main_guarded_or_not(web: WebParts, guarded: bool) -> None:
    client, _, _, store, _, _, _ = web
    await login(client)
    await store.ensure_session("web:main", "web")
    await store.set_shielded("web:main", guarded)

    response = await client.post("/delete", json={"thread": "web:main"})
    assert (response.status_code, response.text) == (409, "Main can never be deleted")
    assert await store.channel("web:main") == "web"


async def test_delete_needs_a_chat(web: WebParts) -> None:
    client, *_ = web
    await login(client)
    response = await client.post("/delete", json={"thread": ""})
    assert (response.status_code, response.text) == (400, "no chat named")


@pytest.mark.parametrize(
    ("thread", "channel"), [("+15551234567", "imessage"), ("cli:home", "cli")]
)
async def test_delete_takes_an_imessage_or_terminal_chat_and_its_folder(
    web: WebParts, thread: str, channel: str
) -> None:
    client, _, monitors, store, manager, _, _ = web
    await login(client)
    await manager.create(thread, channel)
    await manager.set_model(thread, channel, "m")
    assert session_dir(thread).exists()
    await monitors.create(
        description="replies",
        watch_channel=channel,
        wake_channel=channel,
        wake_thread=thread,
        predicate={},
    )

    response = await client.post("/delete", json={"thread": thread})
    assert response.status_code == 200
    assert await store.channel(thread) is None
    assert not session_dir(thread).exists()
    [monitor] = await monitors.list_monitors()  # its next match makes the chat anew
    assert monitor.wake_thread == thread


async def test_policy_requires_auth(web: WebParts) -> None:
    client, *_ = web
    assert (await client.get("/policy?thread=web:main")).status_code == 401
    assert (await client.post("/policy", json={"thread": "x"})).status_code == 401


async def test_policy_resolves_the_channel_default_absent_an_override(
    web: WebParts,
) -> None:
    client, _, _, store, _, _, _ = web
    await login(client)
    await store.ensure_session("web:main", "web")

    data = (await client.get("/policy?thread=web:main")).json()
    assert data["channel"] == "web"
    assert data["override"] is None
    assert data["default"] == RICH.to_dict()
    assert data["resolved"] == RICH.to_dict()


async def test_policy_of_a_chat_not_yet_stored_is_the_web_default(
    web: WebParts,
) -> None:
    client, *_ = web
    await login(client)
    body = (await client.get("/policy?thread=web:unsent")).json()
    assert body["resolved"] == RICH.to_dict()


async def test_policy_post_sets_an_override_that_get_reflects(
    web: WebParts,
) -> None:
    client, _, _, store, _, _, _ = web
    await login(client)
    await store.ensure_session("web:main", "web")

    response = await client.post(
        "/policy", json={"thread": "web:main", "policy": COARSE.to_dict()}
    )
    assert response.status_code == 200

    data = (await client.get("/policy?thread=web:main")).json()
    assert data["override"] == COARSE.to_dict()
    assert data["resolved"] == COARSE.to_dict()
    assert data["default"] == RICH.to_dict()  # provenance: default unchanged


async def test_policy_post_partial_fills_from_the_channel_default(
    web: WebParts,
) -> None:
    client, _, _, store, _, _, _ = web
    await login(client)
    await store.ensure_session("web:main", "web")

    response = await client.post(
        "/policy", json={"thread": "web:main", "policy": {"results": "off"}}
    )
    assert response.status_code == 200

    data = (await client.get("/policy?thread=web:main")).json()
    assert data["override"] == {
        "deltas": True,
        "tools": True,
        "results": "off",
        "send_guard": True,
    }


async def test_policy_post_null_clears_the_override_back_to_default(
    web: WebParts,
) -> None:
    client, _, _, store, _, _, _ = web
    await login(client)
    await store.ensure_session("web:main", "web", stream_policy=COARSE.to_dict())

    response = await client.post("/policy", json={"thread": "web:main", "policy": None})
    assert response.status_code == 200

    data = (await client.get("/policy?thread=web:main")).json()
    assert data["override"] is None
    assert data["resolved"] == RICH.to_dict()


async def test_policy_post_rejects_an_unknown_results_mode(web: WebParts) -> None:
    client, _, _, store, _, _, _ = web
    await login(client)
    await store.ensure_session("web:main", "web")

    response = await client.post(
        "/policy",
        json={"thread": "web:main", "policy": {"results": "nope"}},
    )
    assert response.status_code == 400
    assert await store.stream_policy("web:main") is None  # untouched


@bad_stream_policies
async def test_an_unreadable_policy_guards_the_chat_until_the_owner_saves_one(
    web: WebParts,
    engine: AsyncEngine,
    caplog: pytest.LogCaptureFixture,
    stored: str,
) -> None:
    client, _, _, store, _, _, _ = web
    await login(client)
    stranger = "+15551234567"
    await store.ensure_session(stranger, "imessage")
    await store.ensure_session("cli:t", "cli")
    await store_stream_policy(engine, stranger, stored)
    await store_stream_policy(engine, "cli:t", stored)

    async def guards() -> dict[str, bool]:
        rows = (await client.get("/sessions")).json()
        return {row["thread"]: row["send_guard"] for row in rows}

    # The cli chat reaches only the owner, so it never asks, whatever is stored.
    assert await guards() == {stranger: True, "cli:t": False}
    assert caplog.text.count(f"stream policy of {stranger}") == 1

    shown = (await client.get("/policy", params={"thread": "cli:t"})).json()
    guarded = {**COARSE.to_dict(), "send_guard": True}
    assert shown == {
        "channel": "cli",
        "resolved": guarded,
        "default": COARSE.to_dict(),
        "override": guarded,  # not None, so the page offers to reset it
    }

    body = {"thread": stranger, "policy": COARSE.to_dict()}
    assert (await client.post("/policy", json=body)).status_code == 200
    assert await store.stream_policy(stranger) == COARSE.to_dict()
    assert (await guards())[stranger] is False


async def test_policy_override_survives_a_fresh_manager_lookup(
    web: WebParts,
) -> None:
    """AC2: the manager the dispatcher reads per-turn sees the same value —
    the write is the one and only override row, no cache to go stale."""
    client, _, _, store, manager, _, _ = web
    await login(client)
    await store.ensure_session("web:main", "web")
    await client.post(
        "/policy", json={"thread": "web:main", "policy": COARSE.to_dict()}
    )
    assert await manager.stream_policy("web:main") == COARSE.to_dict()


async def test_policy_panel_and_route_wired_into_the_page(web: WebParts) -> None:
    client, *_ = web
    await login(client)
    assert 'id="pol-guard"' in (await client.get("/")).text
    js = (await client.get("/app.js")).text
    assert "/policy" in js and "loadPolicy" in js and "savePolicy" in js


def test_sidebar_cannot_be_stretched_by_a_long_name() -> None:
    # A flex item defaults to min-width:auto, so one long nowrap name widened
    # the sidebar to thousands of px instead of ellipsizing. min-width:0 pins it to
    # its flex-basis.
    rule = STYLES.split("#buffers{", 1)[1].split("}", 1)[0]
    assert "min-width:0" in rule.replace(" ", "")


async def test_assets_are_served(web: WebParts) -> None:
    client, *_ = web
    css = await client.get("/app.css")
    assert css.headers["content-type"].startswith("text/css")
    assert "--ink" in css.text
    js = await client.get("/app.js")
    assert "javascript" in js.headers["content-type"]
    assert "EventSource" in js.text
    assert "/approve" in js.text
    assert "addApproval" in js.text
    # The login page needs these too, so they are served without a session.
    assert "dataset.theme" in (await client.get("/theme.js")).text
    font = await client.get("/lato-bold.woff2")
    assert font.content.startswith(b"wOF2")
    assert "url(/lato-bold.woff2)" in css.text


_SURROGATE_MULTIPART = (
    b"--b\r\n"
    b'Content-Disposition: form-data; name="password"\r\n\r\n'
    b"\xed\xa0\x80\r\n--b--\r\n"
)


@pytest.mark.parametrize(
    ("body", "content_type"),
    [
        (b"password=%ED%A0%80", "application/x-www-form-urlencoded"),
        (b"password=\xed\xa0\x80", "application/x-www-form-urlencoded"),
        (_SURROGATE_MULTIPART, "multipart/form-data; boundary=b"),
    ],
)
async def test_a_login_password_that_is_not_utf8_is_refused_not_a_500(
    web: WebParts, body: bytes, content_type: str
) -> None:
    client, *_ = web
    response = await client.post(
        "/login", content=body, headers={"content-type": content_type}
    )
    assert response.status_code == 401


async def _unread(client: httpx.AsyncClient, thread: str) -> bool:
    rows = {r["thread"]: r for r in (await client.get("/sessions")).json()}
    return bool(rows[thread]["unread"])


async def test_read_requires_auth(web: WebParts) -> None:
    client, *_ = web
    response = await client.post("/read", json={"thread": "web:main"})
    assert response.status_code == 401


async def test_sessions_flags_a_chat_unread_only_for_a_reply(web: WebParts) -> None:
    client, _, _, store, _, _, _ = web
    await login(client)
    await store.ensure_session("web:main", "web")
    await store.append("web:main", [{"role": "user", "content": "hi"}])
    assert not await _unread(client, "web:main")

    await store.append("web:main", [{"role": "assistant", "content": "done"}])
    assert await _unread(client, "web:main")


async def test_read_clears_the_dot_and_tells_every_tab(web: WebParts) -> None:
    client, _, _, store, _, hub, _ = web
    await login(client)
    await store.ensure_session("web:main", "web")
    await store.append("web:main", [{"role": "assistant", "content": "done"}])
    queue = hub.listen()

    response = await client.post("/read", json={"thread": "web:main"})

    assert response.status_code == 200
    assert not await _unread(client, "web:main")
    frames = []
    while not queue.empty():
        frames.append(queue.get_nowait())
    assert {"type": "read", "thread": "web:main"} in frames


async def test_a_read_that_cleared_nothing_tells_no_tab(web: WebParts) -> None:
    client, _, _, store, _, hub, _ = web
    await login(client)
    await store.ensure_session("web:main", "web")
    await store.append("web:main", [{"role": "user", "content": "hi"}])
    queue = hub.listen()

    response = await client.post("/read", json={"thread": "web:main"})

    assert response.status_code == 200
    assert await store.unseen() == {}  # the mark moved all the same
    assert queue.empty()


async def test_a_read_mark_survives_a_restart(
    web: WebParts, engine: AsyncEngine
) -> None:
    client, _, _, store, *_ = web
    await login(client)
    await store.ensure_session("web:main", "web")
    await store.append("web:main", [{"role": "assistant", "content": "done"}])
    await client.post("/read", json={"thread": "web:main"})

    _, (restarted, *_rest) = build_app(engine)
    await login(restarted)
    assert not await _unread(restarted, "web:main")


async def test_every_signed_in_post_takes_only_application_json(
    web: WebParts,
) -> None:
    client, *_ = web
    app = client._transport.app  # type: ignore[attr-defined]
    guarded = [
        route.path
        for route in app.routes
        if "POST" in (route.methods or ()) and route.path != "/login"
    ]
    assert {"/send", "/approve", "/settings/groups", "/permission-groups/save"} <= {
        *guarded
    }
    body = b'{"thread": "web:main", "text": "hi"}'
    for path in guarded:  # signed out, it says no more than that
        assert (await client.post(path, content=body)).status_code == 401
    await login(client)
    for path in guarded:
        for sent in (None, "text/plain", "application/json-seq", "multipart/form-data"):
            headers = {"content-type": sent} if sent else {}
            reply = await client.post(path, content=body, headers=headers)
            assert reply.status_code == 415, (path, sent)
    assert HANDLED == []

    headers = {"content-type": "Application/JSON; charset=utf-8"}
    reply = await client.post("/send", content=body, headers=headers)
    assert reply.status_code == 202
