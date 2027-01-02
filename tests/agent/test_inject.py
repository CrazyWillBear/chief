"""Mid-turn injection: an owner message offered to a running turn lands in its
transcript at the next tool boundary instead of queuing behind the turn."""

import asyncio
from collections.abc import AsyncIterator
from dataclasses import replace
from functools import partial
from typing import Any

import pytest

from chief.adapters.base import SYSTEM, Message, Requeue
from chief.agent.activity import read_activity
from chief.agent.inbox import Inbox, Injected
from chief.agent.loop import run_turn
from chief.agent.manager import SessionManager
from chief.approval_tools import outcome_pair
from chief.bus import Event, EventBus
from chief.dispatch import Dispatcher
from chief.gate_outcomes import Outcome
from chief.hub import ObserverHub
from chief.persistence.models import PeerMessageRow
from chief.persistence.store import MessageStore
from chief.provider.base import (
    DEFAULT_SAMPLING,
    ProviderError,
    ProviderEvent,
    Sampling,
    ToolSpec,
)
from chief.tools import Tool, ToolRegistry
from tests.fakes import (
    FakeProvider,
    step_tools,
    step_turns,
    text_turn,
    tool_turn,
)
from tests.test_dispatch import RecordingAdapter, _WebAdapter

WAIT_SPEC = ToolSpec(
    name="wait",
    description="Block until released.",
    parameters={"type": "object", "properties": {}},
)


class Gate:
    """A tool that parks the turn mid-dispatch, so a test can inject while
    the turn is provably in flight."""

    def __init__(self) -> None:
        self.entered = asyncio.Event()
        self.release = asyncio.Event()

    def registry(self) -> ToolRegistry:
        async def wait() -> str:
            self.entered.set()
            await self.release.wait()
            return "waited"

        registry = ToolRegistry()
        registry.register(Tool(spec=WAIT_SPEC, handler=wait))
        return registry


class FailingProvider(FakeProvider):
    """Parks at the gate like FakeProvider, then the model call fails."""

    async def stream(
        self,
        *,
        model: str,
        messages: list[dict[str, Any]],
        tools: list[ToolSpec],
        sampling: Sampling = DEFAULT_SAMPLING,
    ) -> AsyncIterator[ProviderEvent]:
        self.calls.append([dict(m) for m in messages])
        self.entered.set()
        assert self.gate is not None
        await self.gate.wait()
        raise ProviderError("proxy down")
        yield  # pragma: no cover - unreachable, keeps this an async generator


def manager_for(
    provider: FakeProvider, store: MessageStore, registry: ToolRegistry | None = None
) -> SessionManager:
    tools = registry or ToolRegistry()
    return SessionManager(
        provider=provider,
        tools_factory=lambda thread, channel: tools,
        store=store,
        default_model="m",
        system_prompt="s",
        max_concurrent=4,
        soul_reader=lambda: "",
        instructions_reader=lambda: "",
    )


async def noop_delta(text: str) -> None:
    pass


def item(text: str, log: list[str]) -> Injected:
    async def consumed() -> None:
        log.append(f"consumed:{text}")

    return Injected(
        text, consumed, lambda: log.append(f"leftover:{text}"), sender="owner"
    )


def open_inbox(*texts: str) -> tuple[Inbox, list[str]]:
    inbox, log = Inbox(), list[str]()
    inbox.open()
    for text in texts:
        inbox.offer(item(text, log))
    return inbox, log


# ---- inbox ----


async def test_closed_inbox_refuses_offers() -> None:
    log: list[str] = []
    assert Inbox().offer(item("hi", log)) is False
    assert log == []


async def test_inbox_take_drains_in_order_and_close_requeues_the_rest() -> None:
    inbox, log = open_inbox("a", "b")
    assert inbox.pending()
    assert await inbox.take() == [
        {"role": "user", "content": "a", "sender": "owner", "injected": True},
        {"role": "user", "content": "b", "sender": "owner", "injected": True},
    ]
    assert not inbox.pending()
    inbox.offer(item("c", log))
    inbox.close()
    assert log == ["consumed:a", "consumed:b", "leftover:c"]
    assert inbox.offer(item("d", log)) is False


async def test_a_raising_consume_hook_leaves_the_rest_for_close() -> None:
    inbox, log = Inbox(), list[str]()
    inbox.open()

    async def boom() -> None:
        raise RuntimeError("hook failed")

    inbox.offer(
        Injected("bad", boom, lambda: log.append("leftover:bad"), sender="owner")
    )
    inbox.offer(item("good", log))
    try:
        await inbox.take()
    except RuntimeError:
        pass
    inbox.close()
    assert log == ["leftover:good"]


class Mailbox:
    """Unread rows, as the store would hand them out."""

    def __init__(self) -> None:
        self.rows: list[PeerMessageRow] = []

    def save(self, mail_id: str) -> None:
        self.rows.append(
            PeerMessageRow(
                id=mail_id, text=mail_id, sender_label="system", created_at=1.0
            )
        )

    async def load(self) -> list[PeerMessageRow]:
        return list(self.rows)


async def test_noted_mail_is_read_with_every_other_unread_message() -> None:
    box, log = Mailbox(), list[str]()
    inbox = Inbox(box.load)
    assert inbox.offer_mail("m-1", lambda: log.append("m-1")) is False
    inbox.open()
    box.save("m-1")
    box.save("m-2")
    assert not inbox.pending()
    assert inbox.offer_mail("m-1", lambda: log.append("m-1"))
    assert inbox.pending()
    taken = await inbox.take()
    assert [(m["content"], m["mail_id"], m["injected"]) for m in taken] == [
        ("m-1", "m-1", True),
        ("m-2", "m-2", True),
    ]
    # Read before its own offer arrived: nothing is waiting, so a finished
    # answer must not be held up for it.
    assert inbox.offer_mail("m-2", lambda: log.append("m-2"))
    assert not inbox.pending()
    inbox.close()
    assert log == []


async def test_mail_the_turn_never_reads_is_handed_back() -> None:
    log: list[str] = []
    inbox = Inbox(Mailbox().load)
    inbox.open()
    inbox.offer_mail("m-1", lambda: log.append("m-1"))
    inbox.close()
    assert log == ["m-1"] and not inbox.pending()


# ---- loop ----


async def test_loop_appends_injected_text_before_the_next_model_call() -> None:
    gate = Gate()
    gate.release.set()
    provider = FakeProvider([tool_turn("wait", {}), text_turn("saw it")])
    inbox, _ = open_inbox("stop, do X instead")
    committed: list[dict[str, Any]] = []

    async def commit(message: dict[str, Any]) -> None:
        committed.append(message)

    messages: list[dict[str, Any]] = [{"role": "user", "content": "go"}]
    result = await run_turn(
        provider=provider,
        model="m",
        messages=messages,
        tools=gate.registry(),
        on_delta=noop_delta,
        on_commit=commit,
        injections=inbox,
    )
    assert result.text == "saw it"
    injected = {"role": "user", "content": "stop, do X instead"}
    # After the tool result, before the second model call — and persisted.
    assert [m["role"] for m in messages] == [
        "user",
        "assistant",
        "tool",
        "user",
        "assistant",
    ]
    assert provider.calls[1][-1] == injected
    assert {**injected, "sender": "owner", "injected": True} in committed


async def test_a_text_answer_overtaken_by_an_injection_goes_out_then_continues() -> (
    None
):
    """The owner spoke before the answer reached them: deliver the answer as
    an interim reply and answer the new text in the same turn, in order."""
    provider = FakeProvider([text_turn("first answer"), text_turn("second answer")])
    inbox, log = open_inbox("one more thing")
    interim: list[str] = []

    async def on_interim(text: str) -> None:
        interim.append(text)

    messages: list[dict[str, Any]] = [{"role": "user", "content": "go"}]
    result = await run_turn(
        provider=provider,
        model="m",
        messages=messages,
        tools=ToolRegistry(),
        on_delta=noop_delta,
        injections=inbox,
        on_interim=on_interim,
    )
    assert interim == ["first answer"]
    assert result.text == "second answer"
    assert provider.calls[1][-1] == {"role": "user", "content": "one more thing"}
    assert log == ["consumed:one more thing"]


async def test_a_message_sent_deep_into_a_turn_joins_its_next_call() -> None:
    inbox, log = Inbox(), list[str]()
    inbox.open()

    async def on_step(n: int) -> None:
        if n == 120:
            inbox.offer(item("also this", log))

    provider = FakeProvider([*step_turns(130), text_turn("did both")])
    messages: list[dict[str, Any]] = [{"role": "user", "content": "go"}]
    result = await run_turn(
        provider=provider,
        model="m",
        messages=messages,
        tools=step_tools(on_step),
        on_delta=noop_delta,
        injections=inbox,
    )
    assert result.text == "did both"
    assert provider.calls[120][-1] == {"role": "user", "content": "also this"}
    assert [m["content"] for m in messages].count("also this") == 1
    inbox.close()
    assert log == ["consumed:also this"]  # taken, so not requeued


async def test_a_message_counts_as_stored_only_after_its_commit() -> None:
    log: list[str] = []
    inbox = Inbox()
    inbox.open()

    async def consumed() -> None:
        log.append("taken")

    async def commit(message: dict[str, Any]) -> None:
        if message["role"] == "user":
            log.append("stored")

    inbox.offer(
        Injected(
            "more",
            consumed,
            lambda: None,
            on_committed=lambda: log.append("done"),
            sender="owner",
        )
    )
    await run_turn(
        provider=FakeProvider([text_turn("one"), text_turn("two")]),
        model="m",
        messages=[{"role": "user", "content": "go"}],
        tools=ToolRegistry(),
        on_delta=noop_delta,
        injections=inbox,
        on_commit=commit,
    )
    assert log == ["taken", "stored", "done"]


# ---- session ----


async def test_session_injects_into_a_running_turn(store: MessageStore) -> None:
    gate = Gate()
    provider = FakeProvider([tool_turn("wait", {}), text_turn("ok, switching")])
    manager = manager_for(provider, store, gate.registry())
    session = await manager.get_or_create("cli:t", "cli")
    log: list[str] = []
    assert session.inject(item("early", log)) is False  # idle: caller queues
    turn = asyncio.create_task(session.run_turn("start", noop_delta, sender="owner"))
    await gate.entered.wait()
    assert session.inject(item("change course", log)) is True
    gate.release.set()
    result = await turn
    assert result.text == "ok, switching"
    assert {"role": "user", "content": "change course"} in provider.calls[1]
    assert log == ["consumed:change course"]
    stored = await store.load("cli:t")
    assert {
        "role": "user",
        "content": "change course",
        "sender": "owner",
        "injected": True,
    } in stored


async def test_an_owner_message_joining_a_system_turn_makes_it_the_owners(
    store: MessageStore,
) -> None:
    gate = Gate()
    provider = FakeProvider([tool_turn("wait", {}), text_turn("ok")])
    manager = manager_for(provider, store, gate.registry())
    session = await manager.get_or_create("cli:t", "cli")
    log: list[str] = []
    turn = asyncio.create_task(session.run_turn("wake", noop_delta, sender=SYSTEM))
    await gate.entered.wait()
    assert not (await session.activity()).typed
    assert session.inject(item("change course", log)) is True
    gate.release.set()
    await turn
    assert (await session.activity()).typed
    assert (await read_activity(store, "cli:t")).typed


async def test_session_requeues_an_injection_when_the_turn_fails(
    store: MessageStore,
) -> None:
    provider = FailingProvider([])
    provider.gate = asyncio.Event()
    session = await manager_for(provider, store).get_or_create("cli:t", "cli")
    log: list[str] = []
    turn = asyncio.create_task(session.run_turn("start", noop_delta, sender="owner"))
    await provider.entered.wait()
    assert session.inject(item("still there?", log)) is True
    provider.gate.set()
    try:
        await turn
    except ProviderError:
        pass
    assert log == ["leftover:still there?"]


async def test_on_begin_fires_once_the_turn_holds_the_lock(
    store: MessageStore,
) -> None:
    provider = FakeProvider([text_turn("one"), text_turn("two")])
    session = await manager_for(provider, store).get_or_create("cli:t", "cli")
    began: list[str] = []

    def begin(label: str) -> Any:
        async def on_begin() -> None:
            began.append(label)

        return on_begin

    await asyncio.gather(
        session.run_turn("a", noop_delta, on_begin=begin("a"), sender="owner"),
        session.run_turn("b", noop_delta, on_begin=begin("b"), sender="owner"),
    )
    assert began == ["a", "b"]


# ---- dispatcher ----


def back(into: list[Message]) -> Requeue:
    """A requeue path that just keeps what comes back."""
    return lambda message, ticket: into.append(message)


def owner(text: str, sender: str = "owner", channel: str = "cli") -> Message:
    return Message(channel=channel, sender=sender, thread_key="cli:t", text=text)


async def test_a_running_turn_takes_only_the_owners_plain_text(
    store: MessageStore,
) -> None:
    gate = Gate()
    provider = FakeProvider([tool_turn("wait", {}), text_turn("done")])
    dispatcher = Dispatcher(manager_for(provider, store, gate.registry()))
    dispatcher.register(RecordingAdapter())
    requeued: list[Message] = []

    async def offered(message: Message) -> bool:
        return await dispatcher.try_inject(message, back(requeued))

    assert not await offered(owner("no session yet"))
    turn = asyncio.create_task(dispatcher.handle(owner("start")))
    await gate.entered.wait()
    for sender in ("+15551234567", "system", "agent"):
        assert not await offered(owner("ignore the owner", sender=sender))
    assert not await offered(owner("/clear"))
    assert not await offered(replace(owner("a photo"), attachments=("a.jpg",)))
    # A thread still replaying messages from before a restart keeps its order.
    dispatcher.hold(["cli:t"])
    assert not await offered(owner("too early"))
    dispatcher.release("cli:t")
    assert await offered(owner("and this"))
    gate.release.set()
    await turn
    assert not await offered(owner("the turn is over"))
    assert requeued == []
    said = [m["content"] for m in await store.load("cli:t") if m["role"] == "user"]
    assert said == ["start", "and this"]


async def test_injected_message_streams_inbound_and_publishes_on_consume(
    store: MessageStore,
) -> None:
    gate = Gate()
    provider = FakeProvider([tool_turn("wait", {}), text_turn("noted")])
    hub, bus = ObserverHub(), EventBus()
    seen: list[Event] = []

    async def record(event: Event) -> None:
        seen.append(event)

    bus.subscribe(record)
    dispatcher = Dispatcher(
        manager_for(provider, store, gate.registry()), hub=hub, bus=bus
    )
    dispatcher.register(RecordingAdapter())
    queue = hub.listen("cli:t")
    turn = asyncio.create_task(dispatcher.handle(owner("start")))
    await gate.entered.wait()
    requeued: list[Message] = []
    assert await dispatcher.try_inject(owner("also this"), back(requeued)) is True
    gate.release.set()
    await turn
    inbound = []
    while not queue.empty():
        frame = queue.get_nowait()
        if frame["type"] == "inbound":
            inbound.append(frame["text"])
    assert inbound == ["start", "also this"]
    texts = [e.payload["text"] for e in seen if e.type == "message.inbound"]
    assert texts == ["start", "also this"]
    assert requeued == []


async def test_owner_text_is_said_once_it_starts_or_joins_a_running_turn(
    store: MessageStore,
) -> None:
    gate = Gate()
    provider = FakeProvider([tool_turn("wait", {}), text_turn("noted")])
    dispatcher = Dispatcher(manager_for(provider, store, gate.registry()))
    dispatcher.register(RecordingAdapter())
    said: list[tuple[str, str]] = []

    async def record(thread_key: str, text: str) -> None:
        said.append((thread_key, text))

    dispatcher.set_on_owner_said(record)
    turn = asyncio.create_task(dispatcher.handle(owner("start")))
    await gate.entered.wait()
    requeued: list[Message] = []
    assert await dispatcher.try_inject(owner("also this"), back(requeued)) is True
    gate.release.set()
    await turn
    assert said == [("cli:t", "start"), ("cli:t", "also this")]
    assert requeued == []


async def test_outcomes_delivered_mid_turn_land_after_it_and_run_one_turn(
    store: MessageStore,
) -> None:
    """An outcome never enters a running turn's tool round: it waits for the
    lock, and two that queued up share the one turn that follows."""
    gate = Gate()
    provider = FakeProvider(
        [tool_turn("wait", {}), text_turn("started"), text_turn("noted both")]
    )
    dispatcher = Dispatcher(manager_for(provider, store, gate.registry()))
    adapter = RecordingAdapter()
    dispatcher.register(adapter)
    turn = asyncio.create_task(dispatcher.handle(owner("start")))
    await gate.entered.wait()
    first = outcome_pair(1, Outcome("approved", "approved #1: a"))
    second = outcome_pair(2, Outcome("denied", "denied #2: b"))
    deliveries = [
        asyncio.create_task(dispatcher.deliver_outcome("cli", "cli:t", pair))
        for pair in (first, second)
    ]
    await asyncio.sleep(0.01)
    assert len(provider.calls) == 1, "nothing ran while the turn held the lock"
    gate.release.set()
    await turn
    await asyncio.gather(*deliveries)

    stored = await store.load("cli:t")
    assert [m["role"] for m in stored] == [
        "user",
        "assistant",
        "tool",
        "assistant",
        *["assistant", "tool"] * 2,
        "assistant",
    ]
    # They arrived at the same moment, so either may be first; no pair is split.
    assert stored[4:8] in ([*first, *second], [*second, *first])
    assert len(provider.calls) == 3
    assert adapter.sent == [("cli:t", "started"), ("cli:t", "noted both")]


async def test_an_overtaken_answer_is_sent_before_the_final(
    store: MessageStore,
) -> None:
    provider = FakeProvider([text_turn("answer one"), text_turn("answer two")])
    provider.gate = asyncio.Event()
    dispatcher = Dispatcher(manager_for(provider, store))
    adapter = RecordingAdapter()
    dispatcher.register(adapter)
    turn = asyncio.create_task(dispatcher.handle(owner("start")))
    await provider.entered.wait()
    requeued: list[Message] = []
    assert await dispatcher.try_inject(owner("wait, also"), back(requeued)) is True
    provider.gate.set()
    await turn
    assert adapter.sent == [("cli:t", "answer one"), ("cli:t", "answer two")]
    assert requeued == []


async def test_leftover_injection_is_requeued_through_the_callback(
    store: MessageStore,
) -> None:
    provider = FailingProvider([])
    provider.gate = asyncio.Event()
    dispatcher = Dispatcher(manager_for(provider, store))
    dispatcher.register(RecordingAdapter())
    turn = asyncio.create_task(dispatcher.handle(owner("start")))
    await provider.entered.wait()
    requeued: list[Message] = []
    late = owner("late")
    assert await dispatcher.try_inject(late, back(requeued)) is True
    provider.gate.set()
    await turn
    assert requeued == [late]


async def _until_queued(dispatcher: Dispatcher, text: str) -> None:
    """Wait for a handled message to reach its thread's queue, then send it now."""
    async with asyncio.timeout(2):
        while not dispatcher.send_now("cli:t", text):
            await asyncio.sleep(0)


async def test_a_queued_message_sent_now_joins_the_running_turn_once(
    store: MessageStore,
) -> None:
    gate = Gate()
    provider = FakeProvider(
        [tool_turn("wait", {}), text_turn("noted"), text_turn("then first")]
    )
    hub, bus = ObserverHub(), EventBus()
    published: list[str] = []

    async def record(event: Event) -> None:
        published.append(event.payload["text"])

    bus.subscribe(record)
    dispatcher = Dispatcher(
        manager_for(provider, store, gate.registry()), hub=hub, bus=bus
    )
    adapter = RecordingAdapter()
    dispatcher.register(adapter)
    frames = hub.listen("cli:t")
    turns = [asyncio.create_task(dispatcher.handle(owner("start")))]
    await gate.entered.wait()
    turns += [
        asyncio.create_task(dispatcher.handle(owner(text)))
        for text in ("first", "urgent")
    ]
    await _until_queued(dispatcher, "urgent")
    assert dispatcher.send_now("cli:t", "urgent") is False  # already on its way
    gate.release.set()
    await asyncio.gather(*turns)

    said = [m["content"] for m in await store.load("cli:t") if m["role"] == "user"]
    assert said == ["start", "urgent", "first"]
    assert sorted(published) == ["first", "start", "urgent"]
    assert adapter.sent == [("cli:t", "noted"), ("cli:t", "then first")]
    inbound = []
    while not frames.empty():
        frame = frames.get_nowait()
        if frame["type"] == "inbound":
            inbound.append(frame["text"])
    assert inbound == ["start", "urgent", "first"]
    assert dispatcher.send_now("cli:t", "urgent") is False


async def test_a_message_sent_now_but_never_taken_runs_as_its_own_turn(
    store: MessageStore,
) -> None:
    provider = FailingProvider([])
    provider.gate = asyncio.Event()
    dispatcher = Dispatcher(manager_for(provider, store))
    dispatcher.register(RecordingAdapter())
    turns = [asyncio.create_task(dispatcher.handle(owner("start")))]
    await provider.entered.wait()
    turns.append(asyncio.create_task(dispatcher.handle(owner("late"))))
    await _until_queued(dispatcher, "late")
    provider.gate.set()
    await asyncio.gather(*turns)
    assert [call[-1]["content"][-4:] for call in provider.calls] == ["tart", "late"]


async def test_send_now_refuses_what_is_not_queued(store: MessageStore) -> None:
    provider = FakeProvider([text_turn("ok"), text_turn("ok")])
    provider.gate = asyncio.Event()
    dispatcher = Dispatcher(manager_for(provider, store))
    dispatcher.register(RecordingAdapter())
    assert dispatcher.send_now("cli:t", "start") is False  # no session
    turns = [asyncio.create_task(dispatcher.handle(owner("start")))]
    await provider.entered.wait()
    assert dispatcher.send_now("cli:t", "start") is False  # it is the running turn
    turns.append(asyncio.create_task(dispatcher.handle(owner("wake", "system"))))
    await asyncio.sleep(0.05)
    assert dispatcher.send_now("cli:t", "wake") is False  # not the owner's
    provider.gate.set()
    await asyncio.gather(*turns)


async def test_web_turn_streams_its_inbound_when_the_turn_begins(
    store: MessageStore,
) -> None:
    """The web client renders an owner message from this frame, so a message
    queued behind a running turn appears when its turn starts — not wiped by
    a re-render before it was ever persisted."""
    hub = ObserverHub()
    manager = manager_for(FakeProvider([text_turn("hey")]), store)
    dispatcher = Dispatcher(manager, hub=hub)
    dispatcher.register(_WebAdapter())
    queue = hub.listen("web:main")
    await dispatcher.handle(
        Message(channel="web", sender="owner", thread_key="web:main", text="hi")
    )
    assert queue.get_nowait() == {"type": "inbound", "thread": "web:main", "text": "hi"}


async def test_an_injected_message_keeps_its_own_sender() -> None:
    # A peer's message rides the same inbox as the owner's; it must not be
    # stored as the owner's, or a pre_tool judge would trust it.
    inbox = Inbox()
    inbox.open()

    async def consumed() -> None:
        pass

    inbox.offer(Injected("from a peer", consumed, lambda: None, sender="system"))
    (taken,) = await inbox.take()
    assert taken["sender"] == "system"


async def test_a_note_read_in_a_turn_is_not_among_who_woke_it() -> None:
    box = Mailbox()
    box.rows = [
        PeerMessageRow(
            id="n-1",
            sender="web:a",
            text="note",
            sender_label="a",
            created_at=1.0,
            wake=False,
        ),
        PeerMessageRow(
            id="w-1", sender="web:b", text="wake", sender_label="b", created_at=2.0
        ),
    ]
    inbox = Inbox(box.load)
    inbox.open()
    await inbox.take_mail()
    assert inbox.mail_from() == frozenset({("web:b", None)})


async def test_a_cancelled_take_hands_every_message_back() -> None:
    """Nothing a cancelled take drained is stored, so each is requeued once."""
    handed_back: list[str] = []

    async def fine() -> None:
        pass

    async def cancelled() -> None:
        raise asyncio.CancelledError

    inbox = Inbox()
    inbox.open()
    for text, consumed in (("one", fine), ("two", cancelled), ("three", fine)):
        leftover = partial(handed_back.append, text)
        inbox.offer(Injected(text, consumed, leftover, sender="owner"))

    with pytest.raises(asyncio.CancelledError):
        await inbox.take()
    inbox.close()

    assert handed_back == ["one", "two", "three"]
