"""Dispatcher routing: approvals first, strangers dropped, bus publishing."""

import asyncio
import json
from collections.abc import Awaitable, Callable
from dataclasses import replace
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncEngine

from chief.adapters.base import Adapter, Message
from chief.agent.compaction import Compactor
from chief.agent.manager import SessionManager
from chief.agent.restart_gate import NullTicket
from chief.agent.squad_link import NoSquads
from chief.approval_tools import outcome_pair
from chief.approvals import Answer, Approval, ApprovalBroker, Card
from chief.budget import Budget
from chief.bus import Event, EventBus
from chief.dispatch import COMPACT_NOTICE, Dispatcher
from chief.gate_outcomes import Outcome
from chief.hub import ObserverHub
from chief.persistence.db import make_session_factory
from chief.persistence.models import StrangerRow
from chief.persistence.store import MessageStore
from chief.policy import RICH, StreamPolicy
from chief.provider.base import (
    SENDER_KEY,
    Completion,
    ProviderError,
    ReasoningDelta,
    ToolCall,
    ToolSpec,
    Usage,
)
from chief.provider.images import CARD_ID_KEY, NOTICE_KEY, SYNTHETIC_KEY
from chief.restart.controller import RestartController
from chief.restart.inflight import INFLIGHT_FILE, InflightLog
from chief.strangers import StrangerLog
from chief.tools import Tool, ToolRegistry
from tests.agent.test_compaction import FixedWindow, chat
from tests.fakes import (
    CapturingAdapter,
    FakeProvider,
    Turn,
    bad_stream_policies,
    store_stream_policy,
    text_turn,
    tool_turn,
)
from tests.restart.test_inflight import boot


class RecordingAdapter(Adapter):
    name = "cli"

    def __init__(self) -> None:
        self.sent: list[tuple[str, str]] = []

    async def start(self) -> None:
        pass

    async def stop(self) -> None:
        pass

    async def send(self, thread_key: str, text: str) -> None:
        self.sent.append((thread_key, text))


def make_manager(
    provider: FakeProvider, store: MessageStore, budget: Budget | None = None
) -> SessionManager:
    return SessionManager(
        provider=provider,
        tools_factory=lambda thread, channel: ToolRegistry(),
        store=store,
        default_model="m",
        system_prompt="s",
        max_concurrent=4,
        budget=budget,
    )


def make_restarting_manager(
    controller: RestartController, store: MessageStore, *turns: Turn
) -> SessionManager:
    """A manager whose first turn calls ``restart``; ``turns`` script the rest."""
    registry = ToolRegistry()

    async def fake_restart() -> str:
        controller.request()
        return "restarting"

    registry.register(
        Tool(ToolSpec(name="restart", description="", parameters={}), fake_restart)
    )
    return SessionManager(
        provider=FakeProvider([tool_turn("restart", {}), *turns]),
        tools_factory=lambda thread, channel: registry,
        store=store,
        default_model="m",
        system_prompt="s",
        max_concurrent=4,
        restart_gate=controller,
    )


def owner_message(text: str, sender: str = "owner") -> Message:
    return Message(channel="cli", sender=sender, thread_key="cli:t", text=text)


async def _no_card_send(card: Card) -> None:
    pass


async def test_a_numbered_yes_answers_its_card_and_runs_no_turn(
    store: MessageStore,
) -> None:
    provider = FakeProvider([])
    approvals = ApprovalBroker()
    dispatcher = Dispatcher(make_manager(provider, store), approvals=approvals)
    assert dispatcher.resolve_approval(owner_message("yes 1")) is False  # no card
    card = await approvals.park("cli:t", lambda n: "ok?", _no_card_send)
    await dispatcher.handle(owner_message("yes 1"))
    assert await card.future == Answer(Approval.ONCE)
    assert provider.calls == []


async def test_plain_yes_runs_a_turn_and_leaves_the_card_open(
    store: MessageStore,
) -> None:
    provider = FakeProvider([text_turn("hello")])
    approvals = ApprovalBroker()
    dispatcher = Dispatcher(make_manager(provider, store), approvals=approvals)
    adapter = RecordingAdapter()
    dispatcher.register(adapter)
    card = await approvals.park("cli:t", lambda n: "ok?", _no_card_send)

    await dispatcher.handle(owner_message("yes"))

    assert adapter.sent == [("cli:t", "hello")]
    assert approvals.pending("cli:t") == [card]


async def test_reply_to_card_resolves_it(store: MessageStore) -> None:
    approvals = ApprovalBroker()
    dispatcher = Dispatcher(make_manager(FakeProvider([]), store), approvals=approvals)
    card = await approvals.park("cli:t", lambda n: "ok?", _no_card_send)
    reply = replace(owner_message("not yet"), replying_to="ok?")

    assert dispatcher.resolve_approval(reply) is True
    assert await card.future == Answer(Approval.DENY, "not yet")


async def test_a_stranger_is_logged_and_published_but_runs_no_turn(
    engine: AsyncEngine, store: MessageStore
) -> None:
    bus = EventBus()
    seen: list[Event] = []

    async def collector(event: Event) -> None:
        seen.append(event)

    bus.subscribe(collector)  # what monitors listen on
    factory = make_session_factory(engine)
    provider = FakeProvider([])
    dispatcher = Dispatcher(
        make_manager(provider, store), bus=bus, strangers=StrangerLog(factory)
    )
    adapter = RecordingAdapter()
    dispatcher.register(adapter)
    await dispatcher.handle(owner_message("/clear", sender="+15559998888"))
    assert (provider.calls, adapter.sent) == ([], [])
    assert [(e.payload["sender"], e.payload["text"]) for e in seen] == [
        ("+15559998888", "/clear")
    ]
    async with factory() as db:
        logged = list(await db.scalars(select(StrangerRow.sender)))
    assert logged == ["+15559998888"]


async def test_restart_turn_fires_restart_after_reply_sent(
    store: MessageStore,
) -> None:
    """A turn requests a restart mid-turn; the dispatcher fires the
    execv only after the reply has been sent, so the reply is never lost."""
    adapter = RecordingAdapter()
    fired: list[list[tuple[str, str]]] = []
    controller = RestartController(lambda: fired.append(list(adapter.sent)))

    dispatcher = Dispatcher(
        make_restarting_manager(controller, store, text_turn("done")),
        restart=controller,
    )
    dispatcher.register(adapter)

    await dispatcher.handle(owner_message("restart please"))

    # Restart fired exactly once, and the reply was already sent when it did.
    assert fired == [[("cli:t", "done")]]


async def test_a_turn_reports_its_start_and_a_failure_to_the_hooks(
    store: MessageStore,
) -> None:
    dispatcher = Dispatcher(make_manager(FakeProvider([ProviderError("down")]), store))
    dispatcher.register(RecordingAdapter())
    starts: list[str] = []
    stops: list[tuple[str, str, bool]] = []

    async def on_start(thread_key: str) -> None:
        starts.append(thread_key)

    async def on_stop(thread_key: str, text: str, failed: bool) -> None:
        stops.append((thread_key, text, failed))

    dispatcher.set_on_start(on_start)
    dispatcher.set_on_stop(on_stop)
    await dispatcher.handle(owner_message("hi"))
    assert starts == ["cli:t"]
    assert stops == [("cli:t", "error: down", True)]


class _Commands:
    """Answers "/clear" itself and rewrites "/skill" into a turn."""

    async def run(self, message: Message) -> str | Message | None:
        if message.text == "/clear":
            return "cleared"
        if message.text == "/skill":
            return replace(message, text="the skill's words")
        return None


class _Refusing(NoSquads):
    async def typing_refusal(self, thread_key: str) -> str | None:
        return "has finished its job"


async def test_only_the_owners_own_words_reach_the_said_hook(
    store: MessageStore,
) -> None:
    provider = FakeProvider([text_turn("one"), text_turn("two")])
    dispatcher = Dispatcher(make_manager(provider, store))
    dispatcher.register(RecordingAdapter())
    dispatcher.set_commands(_Commands())
    said: list[tuple[str, str]] = []

    async def record(thread_key: str, text: str) -> None:
        said.append((thread_key, text))

    dispatcher.set_on_owner_said(record)
    await dispatcher.handle(owner_message("/clear"))
    await dispatcher.handle(owner_message("/skill"))
    await dispatcher.handle(owner_message("hi"))
    await dispatcher.handle(owner_message("from a peer", sender="peer"))
    assert said == [("cli:t", "hi")]


async def test_a_refused_owner_text_is_not_said_to_the_hook(
    store: MessageStore,
) -> None:
    manager = make_manager(FakeProvider([]), store)
    manager.set_squads(_Refusing())
    dispatcher = Dispatcher(manager)
    dispatcher.register(RecordingAdapter())
    said: list[str] = []

    async def record(thread_key: str, text: str) -> None:
        said.append(text)

    dispatcher.set_on_owner_said(record)
    await dispatcher.handle(owner_message("hi"))
    assert said == []


@pytest.mark.parametrize(
    ("failure", "told"),
    [
        (ProviderError("proxy down (http://p/v1)"), "error: proxy down (http://p/v1)"),
        # Any other failure may carry internals, so the owner gets fixed text.
        (
            RuntimeError("a secret traceback detail"),
            "error: something went wrong running that turn",
        ),
    ],
    ids=["ProviderError", "RuntimeError"],
)
async def test_a_failed_turn_tells_the_owner(
    store: MessageStore, failure: Exception, told: str
) -> None:
    dispatcher = Dispatcher(make_manager(FakeProvider([failure]), store))
    adapter = RecordingAdapter()
    dispatcher.register(adapter)
    await dispatcher.handle(owner_message("hi"))
    assert adapter.sent == [("cli:t", told)]


async def test_a_refused_setting_reaches_the_owner_after_the_reply(
    store: MessageStore,
) -> None:
    note = "m doesn't take effort; turned it off in config.yaml"
    provider = FakeProvider([[Completion(text="done", notes=(note,))]])
    dispatcher = Dispatcher(make_manager(provider, store))
    adapter = RecordingAdapter()
    dispatcher.register(adapter)
    await dispatcher.handle(owner_message("hi"))
    assert adapter.sent == [("cli:t", "done"), ("cli:t", note)]


async def test_owner_message_is_published_system_wake_is_not(
    store: MessageStore,
) -> None:
    bus = EventBus()
    seen: list[Event] = []

    async def collector(event: Event) -> None:
        seen.append(event)

    bus.subscribe(collector)
    provider = FakeProvider([text_turn("a"), text_turn("b")])
    dispatcher = Dispatcher(make_manager(provider, store), bus=bus)
    dispatcher.register(RecordingAdapter())
    await dispatcher.handle(owner_message("from owner"))
    await dispatcher.handle(owner_message("wake!", sender="system"))
    inbound = [e.payload["text"] for e in seen if e.type == "message.inbound"]
    assert inbound == ["from owner"]
    assert len(provider.calls) == 2  # both still ran turns
    users = [m for m in await store.load("cli:t") if m["role"] == "user"]
    assert [m["sender"] for m in users] == ["owner", "system"]


def _read_file_registry() -> ToolRegistry:
    registry = ToolRegistry()

    async def read_file(**_: object) -> str:
        return "file contents"

    registry.register(
        Tool(ToolSpec(name="read_file", description="", parameters={}), read_file)
    )
    return registry


def _drain(queue: asyncio.Queue[dict[str, Any]]) -> list[dict[str, Any]]:
    frames = []
    while not queue.empty():
        frames.append(queue.get_nowait())
    return frames


def _frame(type_: str, **fields: str) -> dict[str, Any]:
    return {"type": type_, "thread": "cli:t", **fields}


_INBOUND = _frame("inbound", text="hi")
_THINKING = _frame("thinking", text="plan")
_TOOL = _frame("tool", call_id="c1", name="read_file")
_ENDING = [
    _frame("final", text="done"),
    _frame("tick", channel="cli"),
]
_DELTAS = [_frame("delta", text="do"), _frame("delta", text="ne")]


@pytest.mark.parametrize(
    ("policy", "streamed"),
    [
        (RICH, [_THINKING, _TOOL, *_DELTAS]),
        (StreamPolicy(deltas=True), [_THINKING, *_DELTAS]),
        # The client loads a lazy result itself, by the call id.
        (StreamPolicy(tools=True, results="lazy"), [_TOOL]),
        (
            StreamPolicy(tools=True, results="inline"),
            [_TOOL, _frame("result", call_id="c1", result="file contents")],
        ),
        # With results off there is nothing to load, so no id either.
        (
            StreamPolicy(tools=True, results="off"),
            [_frame("tool", name="read_file")],
        ),
        (StreamPolicy(), []),
    ],
    ids=["rich", "deltas", "tools-lazy", "tools-inline", "tools-off", "coarse"],
)
async def test_a_tapped_client_sees_exactly_what_the_policy_allows(
    store: MessageStore, policy: StreamPolicy, streamed: list[dict[str, Any]]
) -> None:
    call = ToolCall(id="c1", name="read_file", arguments={})
    script: list[Any] = [
        [ReasoningDelta("plan"), Completion(text="", tool_calls=(call,))],
        text_turn("done"),
    ]
    registry = _read_file_registry()
    manager = SessionManager(
        provider=FakeProvider(script),
        tools_factory=lambda thread, channel: registry,
        store=store,
        default_model="m",
        system_prompt="s",
        max_concurrent=4,
    )
    hub = ObserverHub()
    dispatcher = Dispatcher(manager, hub=hub, channel_defaults={"cli": policy})
    adapter = RecordingAdapter()
    dispatcher.register(adapter)
    tapped, other = hub.listen("cli:t"), hub.listen("cli:other")
    await dispatcher.handle(owner_message("hi"))
    assert _drain(tapped) == [_INBOUND, *streamed, *_ENDING]
    assert _drain(other) == [_ENDING[-1]]  # tapped into another thread
    assert adapter.sent == [("cli:t", "done")]  # the origin channel still delivers


class _StubCommands:
    async def run(self, message: Message) -> str | Message | None:
        return "answer" if message.text.startswith("/") else None


async def test_web_command_answer_is_a_command_frame_not_a_final(
    store: MessageStore,
) -> None:
    """A web client must never mistake a command's answer for the reply a turn
    is streaming, so web gets a dedicated ``command`` frame (no ``final``)."""
    hub = ObserverHub()
    dispatcher = Dispatcher(make_manager(FakeProvider([]), store), hub=hub)
    dispatcher.set_commands(_StubCommands())
    queue = hub.listen("web:main")
    await dispatcher.handle(
        Message(channel="web", sender="owner", thread_key="web:main", text="/help")
    )
    assert _drain(queue) == [
        {"type": "command", "thread": "web:main", "command": "/help", "text": "answer"}
    ]


async def test_tapped_client_sees_another_channels_command_answer(
    store: MessageStore,
) -> None:
    hub = ObserverHub()
    dispatcher = Dispatcher(make_manager(FakeProvider([]), store), hub=hub)
    dispatcher.set_commands(_StubCommands())
    adapter = RecordingAdapter()
    dispatcher.register(adapter)
    queue = hub.listen("cli:t")
    await dispatcher.handle(owner_message("/help"))
    assert adapter.sent == [("cli:t", "answer")]  # origin channel unchanged
    assert _drain(queue) == [
        {"type": "command", "thread": "cli:t", "command": "/help", "text": "answer"}
    ]


async def test_an_owner_command_in_a_chat_counts_as_the_owner_typing_there(
    store: MessageStore,
) -> None:
    dispatcher = Dispatcher(make_manager(FakeProvider([]), store), hub=ObserverHub())
    dispatcher.set_commands(_StubCommands())
    dispatcher.register(RecordingAdapter())
    await store.ensure_session("cli:t", "cli")
    await store.set_made_by("cli:t", "cli:agent")
    assert await store.made_unasked("cli:t", "cli:agent")
    await dispatcher.handle(owner_message("/help"))
    assert not await store.made_unasked("cli:t", "cli:agent")


async def test_an_answer_to_a_card_does_not_count_as_the_owner_typing_there(
    store: MessageStore,
) -> None:
    approvals = ApprovalBroker()
    dispatcher = Dispatcher(
        make_manager(FakeProvider([]), store), hub=ObserverHub(), approvals=approvals
    )
    await store.ensure_session("cli:t", "cli")
    await store.set_made_by("cli:t", "cli:agent")
    card = await approvals.park("cli:t", lambda n: "ok?", _no_card_send)
    await dispatcher.handle(owner_message("yes 1"))
    assert card.future.result() == Answer(Approval.ONCE)
    assert await store.made_unasked("cli:t", "cli:agent")


class _WebAdapter(RecordingAdapter):
    name = "web"


@pytest.mark.parametrize(
    ("channel", "sender"), [("cli", "owner"), ("cli", "system"), ("web", "owner")]
)
async def test_a_turn_puts_only_one_tick_on_an_untapped_listener(
    store: MessageStore, channel: str, sender: str
) -> None:
    """Web turns tick too: a buffer nobody is looking at would go dark."""
    hub = ObserverHub()
    provider = FakeProvider([text_turn("x" * 200)])
    dispatcher = Dispatcher(
        make_manager(provider, store), hub=hub, channel_defaults={"cli": RICH}
    )
    dispatcher.register(_WebAdapter() if channel == "web" else RecordingAdapter())
    queue = hub.listen()
    thread = f"{channel}:main"
    await dispatcher.handle(Message(channel, sender, thread, "hi"))
    assert _drain(queue) == [{"type": "tick", "thread": thread, "channel": channel}]


@bad_stream_policies
async def test_a_bad_stream_policy_still_runs_the_turn(
    engine: AsyncEngine,
    store: MessageStore,
    caplog: pytest.LogCaptureFixture,
    stored: str,
) -> None:
    """The channel's default stands in, so the message still gets its answer."""
    await store.ensure_session("cli:t", "cli")
    await store_stream_policy(engine, "cli:t", stored)
    hub = ObserverHub()
    dispatcher = Dispatcher(
        make_manager(FakeProvider([text_turn("hello back")]), store),
        hub=hub,
        channel_defaults={"cli": RICH},
    )
    adapter = RecordingAdapter()
    dispatcher.register(adapter)
    queue = hub.listen("cli:t")
    await dispatcher.handle(owner_message("hi"))
    assert adapter.sent == [("cli:t", "hello back")]
    assert any(frame["type"] == "delta" for frame in _drain(queue))
    assert "could not read the stream policy of cli:t" in caplog.text


async def test_web_origin_turn_omits_the_rich_final(store: MessageStore) -> None:
    """The client tapped into a web thread gets the coarse tick but not a
    dispatcher `final` — the WebAdapter already streamed the rich final, so a
    second one would double-count the focused thread."""
    hub = ObserverHub()
    provider = FakeProvider([text_turn("hello back")])
    dispatcher = Dispatcher(make_manager(provider, store), hub=hub)
    dispatcher.register(_WebAdapter())
    queue = hub.listen("web:main")
    await dispatcher.handle(
        Message(channel="web", sender="owner", thread_key="web:main", text="hi")
    )
    frames = _drain(queue)
    assert not any(f["type"] == "final" for f in frames)
    assert frames == [
        {"type": "inbound", "thread": "web:main", "text": "hi"},
        {
            "type": "tick",
            "thread": "web:main",
            "channel": "web",
        },
    ]


async def test_only_the_owner_is_told_a_compaction_is_running(
    store: MessageStore,
) -> None:
    class Phone(RecordingAdapter):
        name = "imessage"

    adapters = {"cli": RecordingAdapter, "imessage": Phone, "web": _WebAdapter}
    owner_notes: list[str] = []
    hub = ObserverHub()
    cockpit = hub.listen("+1999")
    web_cockpit = hub.listen("web:a")

    async def notify_owner(text: str) -> None:
        owner_notes.append(text)

    async def run(sender: str, thread: str, channel: str = "cli") -> list[str]:
        script = [text_turn("note"), text_turn("reply"), text_turn("dropped")]
        provider = FakeProvider(script)
        manager = SessionManager(
            provider=provider,
            tools_factory=lambda thread, channel: ToolRegistry(),
            store=store,
            default_model="m",
            system_prompt="s",
            max_concurrent=4,
            compactor=Compactor(provider, "m", FixedWindow(100), keep_recent=2),
        )
        await store.ensure_session(thread, channel)
        await store.append(thread, chat(10))
        dispatcher = Dispatcher(
            manager, hub=hub, audience=lambda _channel, key: key != "+1999"
        )
        dispatcher.set_owner_notice(notify_owner)
        adapter = adapters[channel]()
        dispatcher.register(adapter)
        await dispatcher.handle(
            Message(channel=channel, sender=sender, thread_key=thread, text="hi")
        )
        return [text for _, text in adapter.sent]

    assert COMPACT_NOTICE in await run("owner", "cli:a")
    assert COMPACT_NOTICE not in await run("system", "cli:b")
    # Chief's own notice, so it goes out where only text_owner texts the owner.
    assert await run("owner", "+1555", "imessage") == [COMPACT_NOTICE]
    # A stranger's thread reaches someone else: the owner's phone is not told.
    assert await run("owner", "+1999", "imessage") == []
    assert owner_notes == []
    # Only the open cockpit thread shows the notice, once, where its owner sees it.
    notices = [f for f in _drain(cockpit) if f.get("text") == COMPACT_NOTICE]
    assert notices == [{"type": "final", "thread": "+1999", "text": COMPACT_NOTICE}]
    # The web thread reaches only the owner, so its own adapter carries the notice
    # once, and the cockpit gets no copy of it.
    assert (await run("owner", "web:a", "web")).count(COMPACT_NOTICE) == 1
    assert owner_notes == []
    assert not any(f.get("text") == COMPACT_NOTICE for f in _drain(web_cockpit))


async def test_a_quiet_threads_budget_notice_follows_its_reply_in_the_cockpit(
    engine: AsyncEngine, store: MessageStore
) -> None:
    hub = ObserverHub()
    cockpit = hub.listen("+1999")
    budget = Budget(make_session_factory(engine), cap_usd=1.0)
    provider = FakeProvider([[Completion(text="pricey", usage=Usage(cost=0.9))]])
    notify_owner = AsyncMock()
    dispatcher = Dispatcher(
        make_manager(provider, store, budget),
        hub=hub,
        audience=lambda _channel, key: key != "+1999",
    )
    dispatcher.set_owner_notice(notify_owner)
    dispatcher.register(RecordingAdapter())
    await dispatcher.handle(
        Message(channel="cli", sender="owner", thread_key="+1999", text="hi")
    )
    finals = [f["text"] for f in _drain(cockpit) if f["type"] == "final"]
    assert len(finals) == 2
    assert finals[0] == "pricey"
    assert finals[1].startswith("[budget warn")
    notify_owner.assert_awaited_once_with(f"thread +1999: {finals[1]}")


class _Exec(BaseException):
    """Stands in for ``execv``, which never returns (so no turn catches it)."""


class _PendingRestart:
    async def fire_if_requested(self) -> None:
        raise _Exec


def _outcome() -> list[dict[str, Any]]:
    return outcome_pair(1, Outcome("approved", "approved #1: shell ls: done"))


async def test_deliver_outcome_stores_the_pair_before_firing_a_pending_restart(
    store: MessageStore,
) -> None:
    await store.ensure_session("cli:t", "cli")
    provider = FakeProvider([text_turn("never")])
    dispatcher = Dispatcher(make_manager(provider, store), restart=_PendingRestart())
    dispatcher.register(RecordingAdapter())

    with pytest.raises(_Exec):
        await dispatcher.deliver_outcome("cli", "cli:t", _outcome())

    stored = await store.load("cli:t")  # what the next boot reads; no turn is owed
    assert [m["role"] for m in stored] == ["assistant", "tool"]
    assert provider.calls == []


async def test_deliver_outcome_waits_behind_a_thread_held_for_its_resume(
    store: MessageStore,
) -> None:
    await store.ensure_session("cli:t", "cli")
    adapter = RecordingAdapter()
    provider = FakeProvider([text_turn("noted")])
    dispatcher = Dispatcher(
        make_manager(provider, store),
        restart=RestartController(restart=lambda: None),
    )
    dispatcher.register(adapter)
    dispatcher.hold(["cli:t"])

    delivering = asyncio.create_task(
        dispatcher.deliver_outcome("cli", "cli:t", _outcome())
    )
    await asyncio.sleep(0.01)
    assert not delivering.done() and provider.calls == []
    assert await store.load("cli:t") == []  # the replay's turn comes first

    dispatcher.release("cli:t")
    await asyncio.wait_for(delivering, 5)
    assert adapter.sent == [("cli:t", "noted")]


async def test_deliver_outcome_runs_a_turn_with_no_user_message(
    store: MessageStore,
) -> None:
    await store.ensure_session("cli:t", "cli")
    adapter = RecordingAdapter()
    provider = FakeProvider([text_turn("noted")])
    dispatcher = Dispatcher(
        make_manager(provider, store),
        restart=RestartController(restart=lambda: None),
    )
    dispatcher.register(adapter)

    await dispatcher.deliver_outcome("cli", "cli:t", _outcome())

    assert adapter.sent == [("cli:t", "noted")]
    assert [m["role"] for m in await store.load("cli:t")] == [
        "assistant",
        "tool",
        "assistant",
    ]


async def test_an_outcome_behind_a_queued_message_is_read_once_in_its_turn(
    store: MessageStore, tmp_path: Path
) -> None:
    provider = FakeProvider([text_turn("one"), text_turn("two"), text_turn("extra")])
    provider.gate = asyncio.Event()
    dispatcher, adapter = make_inflight_dispatcher(
        provider, store, InflightLog(tmp_path)
    )
    said: list[str] = []

    async def owner_said(thread_key: str, text: str) -> None:
        said.append(text)

    dispatcher.set_on_owner_said(owner_said)
    first = asyncio.create_task(dispatcher.handle(owner_message("first")))
    await asyncio.wait_for(provider.entered.wait(), 5)
    session = dispatcher._manager.peek("cli:t")
    assert session is not None

    async def waiting(turns: int) -> None:
        async with asyncio.timeout(5):
            while len(session.lock._waiters or ()) < turns:
                await asyncio.sleep(0)

    queued = asyncio.create_task(dispatcher.handle(owner_message("next")))
    await waiting(1)
    outcome = _outcome()
    delivery = asyncio.create_task(dispatcher.deliver_outcome("cli", "cli:t", outcome))
    await waiting(2)
    provider.gate.set()
    await asyncio.wait_for(asyncio.gather(first, queued, delivery), 5)

    # Read in the queued message's turn, and no turn of its own follows.
    result = outcome[1]["content"]
    assert [str(call).count(result) for call in provider.calls] == [0, 1]
    assert "next" in str(provider.calls[1][-1]["content"])
    assert [text for _, text in adapter.sent] == ["one", "two"]
    # Stored once, as chief's own call and its result; the owner said only the texts.
    stored = await store.load("cli:t")
    assert [m for m in stored if m.get(SYNTHETIC_KEY)] == [outcome[0]]
    assert [m for m in stored if CARD_ID_KEY in m] == [outcome[1]]
    assert outcome[1]["role"] == "tool"
    owners = [str(m["content"]) for m in stored if m.get(SENDER_KEY) == "owner"]
    assert len(owners) == 2 and not any(result in text for text in owners)
    assert said == ["first", "next"]
    assert InflightLog(tmp_path).take_interrupted() == []


def make_inflight_dispatcher(
    provider: FakeProvider,
    store: MessageStore,
    log: InflightLog,
    restart: Any = None,
) -> tuple[Dispatcher, RecordingAdapter]:
    dispatcher = Dispatcher(
        make_manager(provider, store), restart=restart, inflight=log
    )
    adapter = RecordingAdapter()
    dispatcher.register(adapter)
    return dispatcher, adapter


async def test_a_restart_requested_during_an_outcome_turn_fires(
    store: MessageStore,
) -> None:
    await store.ensure_session("cli:t", "cli")
    fired: list[bool] = []
    controller = RestartController(lambda: fired.append(True))
    dispatcher = Dispatcher(
        make_restarting_manager(controller, store, text_turn("done")),
        restart=controller,
    )
    dispatcher.register(RecordingAdapter())

    await dispatcher.deliver_outcome("cli", "cli:t", _outcome())

    assert fired == [True]


async def test_a_recorded_outcome_is_replayed_after_a_restart(
    store: MessageStore, tmp_path: Path
) -> None:
    await store.ensure_session("cli:t", "cli")
    first, _ = make_inflight_dispatcher(
        FakeProvider([]), store, InflightLog(tmp_path), restart=_PendingRestart()
    )
    with pytest.raises(_Exec):  # stored, then the restart it asked for
        await first.deliver_outcome("cli", "cli:t", _outcome())

    reboot = InflightLog(tmp_path)
    provider = FakeProvider([text_turn("noted")])
    dispatcher, adapter = make_inflight_dispatcher(provider, store, reboot)
    await asyncio.gather(*await boot(dispatcher, reboot))

    assert adapter.sent == [("cli:t", "noted")]
    assert [m["role"] for m in await store.load("cli:t")] == [
        "assistant",
        "tool",
        "assistant",
    ]
    assert InflightLog(tmp_path).take_interrupted() == []


async def test_a_finished_outcome_leaves_no_record(
    store: MessageStore, tmp_path: Path
) -> None:
    await store.ensure_session("cli:t", "cli")
    dispatcher, _ = make_inflight_dispatcher(
        FakeProvider([text_turn("noted")]), store, InflightLog(tmp_path)
    )

    await dispatcher.deliver_outcome("cli", "cli:t", _outcome())

    assert InflightLog(tmp_path).take_interrupted() == []


class FailingSend(RecordingAdapter):
    async def send(self, thread_key: str, text: str) -> None:
        raise RuntimeError("send failed")


class HangingSend(RecordingAdapter):
    def __init__(self) -> None:
        super().__init__()
        self.sending = asyncio.Event()

    async def send(self, thread_key: str, text: str) -> None:
        self.sending.set()
        await asyncio.Event().wait()


@pytest.mark.parametrize(
    "run",
    [
        lambda d: d.handle(owner_message("update", sender="system")),
        lambda d: d.deliver_outcome("cli", "cli:t", _outcome()),
        lambda d: d.replay(owner_message("update"), NullTicket()),
    ],
    ids=["handle", "owed", "replay"],
)
async def test_a_failed_send_still_fires_the_pending_restart_once(
    store: MessageStore,
    caplog: pytest.LogCaptureFixture,
    run: Callable[[Dispatcher], Awaitable[None]],
) -> None:
    await store.ensure_session("cli:t", "cli")
    logged_at_exec: list[bool] = []
    controller = RestartController(
        lambda: logged_at_exec.append("send failed" in caplog.text)
    )
    dispatcher = Dispatcher(
        make_restarting_manager(
            controller, store, text_turn("restarting"), text_turn("hello")
        ),
        restart=controller,
    )
    dispatcher.register(FailingSend())
    other = CapturingAdapter("other")
    dispatcher.register(other)

    with pytest.raises(RuntimeError, match="send failed"):
        await run(dispatcher)
    # The exec ends the process, so no caller could log the error after it.
    assert logged_at_exec == [True]

    await asyncio.wait_for(
        dispatcher.handle(Message("other", "owner", "other:x", "hi")), 3
    )
    assert other.sent == [("other:x", "hello")]
    assert len(logged_at_exec) == 1


async def test_a_cancelled_turn_leaves_its_restart_unfired(
    store: MessageStore,
) -> None:
    fired: list[bool] = []
    controller = RestartController(lambda: fired.append(True))
    dispatcher = Dispatcher(
        make_restarting_manager(controller, store, text_turn("restarting")),
        restart=controller,
    )
    adapter = HangingSend()
    dispatcher.register(adapter)
    turn = asyncio.create_task(dispatcher.handle(owner_message("update")))
    await asyncio.wait_for(adapter.sending.wait(), 3)

    turn.cancel()
    with pytest.raises(asyncio.CancelledError):
        await turn

    assert fired == []


async def test_a_failed_turn_leaves_the_restart_to_a_caller_that_fires_it(
    store: MessageStore,
) -> None:
    fired: list[bool] = []
    controller = RestartController(lambda: fired.append(True))
    dispatcher = Dispatcher(
        make_restarting_manager(controller, store, text_turn("restarting")),
        restart=controller,
    )
    dispatcher.register(FailingSend())

    with pytest.raises(RuntimeError, match="send failed"):
        await dispatcher.handle(owner_message("update"), fire_restart=False)
    assert fired == []

    await controller.fire_if_requested()  # still pending
    assert fired == [True]


async def test_a_failed_outcome_turn_ends_its_record(
    store: MessageStore, tmp_path: Path
) -> None:
    await store.ensure_session("cli:t", "cli")
    dispatcher, _ = make_inflight_dispatcher(
        FakeProvider([text_turn("noted")]), store, InflightLog(tmp_path)
    )
    dispatcher.register(FailingSend())

    with pytest.raises(RuntimeError, match="send failed"):
        await dispatcher.deliver_outcome("cli", "cli:t", _outcome())

    assert InflightLog(tmp_path).take_interrupted() == []


async def test_a_failed_replayed_outcome_ends_its_record(
    store: MessageStore, tmp_path: Path
) -> None:
    await store.ensure_session("cli:t", "cli")
    first, _ = make_inflight_dispatcher(
        FakeProvider([]), store, InflightLog(tmp_path), restart=_PendingRestart()
    )
    with pytest.raises(_Exec):
        await first.deliver_outcome("cli", "cli:t", _outcome())

    reboot = InflightLog(tmp_path)
    dispatcher, _ = make_inflight_dispatcher(
        FakeProvider([text_turn("noted")]), store, reboot
    )
    dispatcher.register(FailingSend())
    await asyncio.gather(*await boot(dispatcher, reboot))  # resume logs the error

    assert json.loads((tmp_path / INFLIGHT_FILE).read_text()) == {}


async def test_a_recorded_outcome_whose_pair_never_got_stored_runs_no_turn(
    store: MessageStore, tmp_path: Path
) -> None:
    InflightLog(tmp_path).track("cli:t", "cli", "system", "")

    reboot = InflightLog(tmp_path)
    provider = FakeProvider([text_turn("never")])
    dispatcher, adapter = make_inflight_dispatcher(provider, store, reboot)
    await asyncio.gather(*await boot(dispatcher, reboot))

    assert provider.calls == [] and adapter.sent == []
    assert InflightLog(tmp_path).take_interrupted() == []


async def test_deliver_outcome_ticks_a_tool_frame_with_each_cockpit_label(
    store: MessageStore,
) -> None:
    await store.ensure_session("cli:t", "cli")
    hub = ObserverHub()
    queue = hub.listen("cli:t")
    dispatcher = Dispatcher(
        make_manager(FakeProvider([text_turn("noted")]), store),
        hub=hub,
        channel_defaults={"cli": RICH},
    )
    dispatcher.register(RecordingAdapter())

    second = outcome_pair(2, Outcome("denied", "denied #2: shell rm: no"))
    await dispatcher.deliver_outcome("cli", "cli:t", [*_outcome(), *second])

    frames = _drain(queue)
    tools = [f for f in frames if f.get("type") == "tool"]
    labels = ["approval #1 → approved", "approval #2 → denied"]
    assert [f["name"] for f in tools] == labels
    assert not [f for f in frames if f.get("type") == "inbound"]


async def test_text_typed_in_the_cockpit_never_answers_a_card(
    store: MessageStore,
) -> None:
    approvals = ApprovalBroker()
    dispatcher = Dispatcher(make_manager(FakeProvider([]), store), approvals=approvals)

    card = await approvals.park("cli:t", lambda n: "ok?", _no_card_send)
    typed = Message("cli", "owner", "cli:t", "yes 1", from_cockpit=True)
    assert dispatcher.resolve_approval(typed) is False
    assert approvals.pending("cli:t") == [card]
    assert dispatcher.resolve_approval(owner_message("yes 1")) is True


async def test_a_peer_message_runs_a_turn_but_is_never_published_nor_an_answer(
    store: MessageStore,
) -> None:
    bus = EventBus()
    published: list[Event] = []

    async def collect(event: Event) -> None:
        published.append(event)

    bus.subscribe(collect)
    approvals = ApprovalBroker()
    provider = FakeProvider([text_turn("noted")])
    dispatcher = Dispatcher(make_manager(provider, store), bus=bus, approvals=approvals)
    adapter = RecordingAdapter()
    dispatcher.register(adapter)
    card = await approvals.park("cli:t", lambda n: "ok?", _no_card_send)
    peer = owner_message("yes 1", sender="peer")

    assert await dispatcher.try_inject(peer, lambda _m, _t: None) is False
    await dispatcher.handle(peer)

    assert adapter.sent == [("cli:t", "noted")]
    assert published == []
    assert approvals.pending("cli:t") == [card]
    assert (await store.load("cli:t"))[0]["sender"] == "peer"


async def test_wake_owed_runs_one_turn_on_a_tool_result_tail(
    store: MessageStore,
) -> None:
    await store.ensure_session("cli:t", "cli")
    await store.append(
        "cli:t",
        [
            {"role": "user", "content": "go"},
            {
                "role": "assistant",
                "content": None,
                "tool_calls": [
                    {
                        "id": "c1",
                        "type": "function",
                        "function": {"name": "look", "arguments": "{}"},
                    }
                ],
            },
            {"role": "tool", "tool_call_id": "c1", "content": "ok"},
        ],
    )
    adapter = RecordingAdapter()
    provider = FakeProvider([text_turn("noted")])
    dispatcher = Dispatcher(make_manager(provider, store))
    dispatcher.register(adapter)

    await dispatcher.wake_owed("cli", "cli:t")

    assert len(provider.calls) == 1
    assert adapter.sent == [("cli:t", "noted")]
    assert (await store.load("cli:t"))[-1] == {"role": "assistant", "content": "noted"}


async def test_wake_owed_does_nothing_on_an_answered_thread(
    store: MessageStore,
) -> None:
    await store.ensure_session("cli:t", "cli")
    await store.append(
        "cli:t",
        [{"role": "user", "content": "go"}, {"role": "assistant", "content": "done"}],
    )
    provider = FakeProvider([text_turn("never")])
    dispatcher = Dispatcher(make_manager(provider, store))
    dispatcher.register(RecordingAdapter())

    await dispatcher.wake_owed("cli", "cli:t")

    assert provider.calls == []


async def test_wake_owed_does_not_recreate_a_deleted_thread(
    store: MessageStore,
) -> None:
    provider = FakeProvider([text_turn("never")])
    dispatcher = Dispatcher(make_manager(provider, store))

    await dispatcher.wake_owed("cli", "cli:gone")

    assert provider.calls == []
    assert await store.channel("cli:gone") is None


async def test_a_card_outcome_does_not_recreate_a_deleted_thread(
    store: MessageStore,
) -> None:
    dispatcher = Dispatcher(make_manager(FakeProvider([]), store))

    await dispatcher.deliver_outcome("cli", "cli:gone", [])

    assert await store.channel("cli:gone") is None


async def test_a_posted_notice_is_recorded_and_sent(store: MessageStore) -> None:
    web = CapturingAdapter("web")
    dispatcher = Dispatcher(make_manager(FakeProvider([]), store))
    dispatcher.register(web)

    assert await dispatcher.post_notice("web", "web:main", "hello") is True

    assert web.sent == [("web:main", "hello")]
    [recorded] = await store.load("web:main")
    assert recorded["content"] == "hello" and recorded[NOTICE_KEY] is True


async def test_a_posted_notice_waits_while_a_tool_call_is_unanswered(
    store: MessageStore,
) -> None:
    call = {
        "id": "c1",
        "type": "function",
        "function": {"name": "x", "arguments": "{}"},
    }
    manager = make_manager(FakeProvider([]), store)
    await manager.get_or_create("web:main", "web")
    await store.append(
        "web:main", [{"role": "assistant", "content": "", "tool_calls": [call]}]
    )
    web = CapturingAdapter("web")
    dispatcher = Dispatcher(manager)
    dispatcher.register(web)

    assert await dispatcher.post_notice("web", "web:main", "hello") is False
    assert web.sent == []


async def test_a_posted_notice_waits_while_a_message_is_unanswered(
    store: MessageStore,
) -> None:
    manager = make_manager(FakeProvider([]), store)
    await manager.get_or_create("web:main", "web")
    await store.append("web:main", [{"role": "user", "content": "are you there?"}])
    web = CapturingAdapter("web")
    dispatcher = Dispatcher(manager)
    dispatcher.register(web)

    assert await dispatcher.post_notice("web", "web:main", "hello") is False
    assert web.sent == []
    assert [m["content"] for m in await store.load("web:main")] == ["are you there?"]


async def test_a_kept_notice_is_sent_live_when_its_thread_refuses_it(
    store: MessageStore,
) -> None:
    manager = make_manager(FakeProvider([]), store)
    await manager.get_or_create("web:main", "web")
    await store.append("web:main", [{"role": "user", "content": "are you there?"}])
    web = CapturingAdapter("web")
    dispatcher = Dispatcher(manager)
    dispatcher.register(web)

    await dispatcher.keep_notice("web", "web:main", "hello")

    assert web.sent == [("web:main", "hello")]
    assert [m["content"] for m in await store.load("web:main")] == ["are you there?"]


async def test_a_notice_says_whether_it_was_sent(
    store: MessageStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    web = CapturingAdapter("web")
    dispatcher = Dispatcher(make_manager(FakeProvider([]), store))
    dispatcher.register(web)
    assert await dispatcher.send_notice("web", "web:main", "hello") is True

    async def down(thread_key: str, text: str) -> None:
        raise ConnectionError("down")

    monkeypatch.setattr(web, "send", down)
    assert await dispatcher.send_notice("web", "web:main", "hello") is False


async def test_a_posted_notice_whose_live_send_fails_is_still_recorded(
    store: MessageStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    web = CapturingAdapter("web")
    dispatcher = Dispatcher(make_manager(FakeProvider([]), store))
    dispatcher.register(web)

    async def down(thread_key: str, text: str) -> None:
        raise OSError("adapter down")

    monkeypatch.setattr(web, "send", down)

    assert await dispatcher.post_notice("web", "web:main", "hello") is True
    assert [m["content"] for m in await store.load("web:main")] == ["hello"]


class _SlowLookup(NoSquads):
    """A squad lookup that waits, then refuses, fails or lets the text through."""

    def __init__(self, answer: str | Exception | None = None) -> None:
        self.looking = asyncio.Event()
        self.release = asyncio.Event()
        self._answer = answer

    async def typing_refusal(self, thread_key: str) -> str | None:
        self.looking.set()
        await self.release.wait()
        if isinstance(self._answer, Exception):
            raise self._answer
        return self._answer


async def _behind_a_running_turn(
    provider: FakeProvider,
    store: MessageStore,
    squads: _SlowLookup,
    bus: EventBus,
    inflight: InflightLog | None = None,
) -> tuple[Dispatcher, RecordingAdapter, asyncio.Task[None], asyncio.Task[None]]:
    """Send "urgent" behind a turn held at the model, up to its squad lookup."""
    provider.gate = asyncio.Event()
    manager = make_manager(provider, store)
    dispatcher = Dispatcher(manager, bus=bus, inflight=inflight)
    adapter = RecordingAdapter()
    dispatcher.register(adapter)
    running = asyncio.create_task(dispatcher.handle(owner_message("start")))
    await provider.entered.wait()
    manager.set_squads(squads)
    urgent = asyncio.create_task(dispatcher.handle(owner_message("urgent")))
    await squads.looking.wait()
    return dispatcher, adapter, running, urgent


# Refused too late, the message stays with the turn that already has it.
@pytest.mark.parametrize("refusal", [None, "has finished its job"])
async def test_a_message_can_be_sent_now_while_its_squad_lookup_runs(
    store: MessageStore, refusal: str | None
) -> None:
    provider = FakeProvider([text_turn("one"), text_turn("two")])
    squads, bus = _SlowLookup(refusal), EventBus()
    published: list[str] = []

    async def record(event: Event) -> None:
        published.append(event.payload["text"])

    bus.subscribe(record)
    dispatcher, adapter, *turns = await _behind_a_running_turn(
        provider, store, squads, bus
    )

    assert dispatcher.send_now("cli:t", "urgent") is True

    squads.release.set()
    assert provider.gate is not None
    provider.gate.set()
    await asyncio.gather(*turns)
    said = [m["content"] for m in await store.load("cli:t") if m["role"] == "user"]
    assert said == ["start", "urgent"]
    assert published == ["start", "urgent"]
    assert adapter.sent == [("cli:t", "one"), ("cli:t", "two")]


async def test_a_refused_message_leaves_the_queue(store: MessageStore) -> None:
    provider = FakeProvider([text_turn("one")])
    squads = _SlowLookup("has finished its job")
    dispatcher, adapter, running, urgent = await _behind_a_running_turn(
        provider, store, squads, EventBus()
    )

    squads.release.set()
    await urgent

    assert dispatcher.send_now("cli:t", "urgent") is False
    assert adapter.sent == [("cli:t", "not sent: has finished its job")]
    assert provider.gate is not None
    provider.gate.set()
    await running
    assert len(provider.calls) == 1


async def test_a_failed_squad_lookup_leaves_nothing_queued(
    store: MessageStore,
) -> None:
    provider = FakeProvider([text_turn("one")])
    squads = _SlowLookup(OSError("disk I/O error"))
    dispatcher, _, running, urgent = await _behind_a_running_turn(
        provider, store, squads, EventBus()
    )

    squads.release.set()
    with pytest.raises(OSError, match="disk I/O error"):
        await urgent

    assert dispatcher.send_now("cli:t", "urgent") is False
    assert provider.gate is not None
    provider.gate.set()
    await running
    assert len(provider.calls) == 1


async def test_a_message_refused_after_it_was_sent_now_never_runs_if_untaken(
    store: MessageStore,
) -> None:
    """The turn that had it dies, so it comes back to a chat now in a squad."""
    provider = FakeProvider([ProviderError("down"), text_turn("ran")])
    waking = asyncio.Event()
    provider.route("WAKE", [text_turn("woken"), text_turn("ran")], hold=waking)
    squads = _SlowLookup("has finished its job")
    dispatcher, adapter, running, urgent = await _behind_a_running_turn(
        provider, store, squads, EventBus()
    )
    wake = asyncio.create_task(dispatcher.handle(owner_message("WAKE", "system")))
    assert dispatcher.send_now("cli:t", "urgent") is True

    squads.release.set()
    assert provider.gate is not None
    provider.gate.set()
    await running
    async with asyncio.timeout(2):
        while len(provider.calls) < 2:  # the wake's turn holds the thread
            await asyncio.sleep(0)
    assert dispatcher.send_now("cli:t", "urgent") is False
    waking.set()
    await asyncio.gather(wake, urgent)

    said = [m["content"] for m in await store.load("cli:t") if m["role"] == "user"]
    assert said == ["start", "WAKE"]
    assert len(provider.calls) == 2
    # Either may reach the thread first.
    assert sorted(text for _, text in adapter.sent[1:]) == [
        "not sent: has finished its job",
        "woken",
    ]


async def test_a_lookup_that_fails_after_send_now_does_not_lose_the_message(
    store: MessageStore,
) -> None:
    """The turn that had it dies, so its own turn is the only one left to run it."""
    provider = FakeProvider([ProviderError("down"), text_turn("ran")])
    squads = _SlowLookup(OSError("disk I/O error"))
    dispatcher, adapter, running, urgent = await _behind_a_running_turn(
        provider, store, squads, EventBus()
    )
    assert dispatcher.send_now("cli:t", "urgent") is True

    squads.release.set()  # the lookup fails while the running turn has the message
    assert provider.gate is not None
    provider.gate.set()
    await asyncio.gather(running, urgent)

    said = [m["content"] for m in await store.load("cli:t") if m["role"] == "user"]
    assert said == ["start", "urgent"]
    assert adapter.sent[-1] == ("cli:t", "ran")


async def test_a_message_handed_back_before_its_lookup_fails_is_not_lost(
    store: MessageStore,
) -> None:
    """The turn that had it dies first, and only then does the lookup fail."""
    provider = FakeProvider([ProviderError("down"), text_turn("ran")])
    squads = _SlowLookup(OSError("disk I/O error"))
    dispatcher, adapter, running, urgent = await _behind_a_running_turn(
        provider, store, squads, EventBus()
    )
    assert dispatcher.send_now("cli:t", "urgent") is True

    assert provider.gate is not None
    provider.gate.set()
    await running  # it has handed the message back
    squads.release.set()
    await urgent

    said = [m["content"] for m in await store.load("cli:t") if m["role"] == "user"]
    assert said == ["start", "urgent"]
    assert adapter.sent[-1] == ("cli:t", "ran")


async def test_a_message_sent_now_is_replayed_if_chief_stops_during_its_lookup(
    store: MessageStore, tmp_path: Path
) -> None:
    provider = FakeProvider([text_turn("never")])
    dispatcher, _, running, urgent = await _behind_a_running_turn(
        provider, store, _SlowLookup(), EventBus(), InflightLog(tmp_path)
    )
    assert dispatcher.send_now("cli:t", "urgent") is True

    urgent.cancel()
    running.cancel()
    await asyncio.gather(running, urgent, return_exceptions=True)

    assert urgent.cancelled()
    held = InflightLog(tmp_path).take_interrupted()
    assert [turn.text for turn in held] == ["start", "urgent"]


async def test_an_answer_during_a_stop_is_refused_with_a_notice_and_runs_no_turn(
    store: MessageStore,
) -> None:
    provider = FakeProvider([])
    approvals = ApprovalBroker()
    dispatcher = Dispatcher(make_manager(provider, store), approvals=approvals)
    card = await approvals.park("cli:t", lambda n: "ok?", _no_card_send)
    approvals.begin_stop()
    assert dispatcher.resolve_approval(owner_message("yes 1")) is True
    await dispatcher.finish()  # a stop lets the notice be saved
    assert not card.future.done()  # the call does not run
    assert provider.calls == []
    texts = [str(m["content"]) for m in await store.load("cli:t")]
    assert any("was not taken and the call did not run" in t for t in texts)


@pytest.mark.parametrize(
    ("command", "said"),
    [(False, [("cli:t", "the skill's words")]), (True, [])],
    ids=["owner's words", "a skill's turn"],
)
async def test_a_replayed_skill_turn_is_not_said_as_the_owners_words(
    store: MessageStore, command: bool, said: list[tuple[str, str]]
) -> None:
    dispatcher = Dispatcher(make_manager(FakeProvider([text_turn("done")]), store))
    dispatcher.register(RecordingAdapter())
    heard: list[tuple[str, str]] = []

    async def record(thread_key: str, text: str) -> None:
        heard.append((thread_key, text))

    dispatcher.set_on_owner_said(record)
    message = owner_message("the skill's words")
    await dispatcher.replay(message, NullTicket(), command=command)
    assert heard == said
