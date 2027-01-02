"""Stopping a turn: the transcript stays valid and the chat goes on."""

import asyncio
import contextlib
from typing import Any

import pytest

from chief.agent.compaction import Compactor
from chief.agent.inbox import Injected
from chief.agent.manager import SessionManager
from chief.agent.session import INTERRUPTED_RESULT, Session, unanswered_calls
from chief.agent.stoppable import STOPPED_TEXT
from chief.budget import Budget
from chief.persistence.store import MessageStore
from chief.provider.base import Completion, Progress, ToolCall, ToolSpec, Usage
from chief.provider.images import NOTICE_KEY
from chief.tools import Tool, ToolRegistry
from tests.agent.test_compaction import FixedWindow, chat
from tests.agent.test_session import make_manager, noop_delta
from tests.fakes import FakeProvider, text_turn, tool_turn

BOUND = 5


def hanging(started: asyncio.Event) -> ToolRegistry:
    async def hang() -> str:
        started.set()
        await asyncio.Event().wait()
        return "never"

    registry = ToolRegistry()
    registry.register(Tool(ToolSpec("hang", "", {"type": "object"}), hang))
    return registry


def run(session: Session, text: str = "go") -> "asyncio.Task[Any]":
    return asyncio.create_task(session.run_turn(text, noop_delta, sender="owner"))


def shape(history: list[dict[str, Any]]) -> list[tuple[str, Any]]:
    return [(m["role"], m.get("content")) for m in history]


async def stopped(session: Session, turn: "asyncio.Task[Any]") -> None:
    async with asyncio.timeout(BOUND):
        assert await session.stop_turn()
        result = await turn
    assert (result.text, result.from_host) == (STOPPED_TEXT, True)
    assert not session.busy


async def assert_next_turn_is_normal(
    session: Session, provider: FakeProvider, store: MessageStore
) -> None:
    provider.gate = None
    provider.then(text_turn("fine"))
    result = await asyncio.wait_for(run(session, "again"), BOUND)
    assert result.text == "fine"
    assert not unanswered_calls(await store.load(session.thread_key))


async def test_stop_ends_a_turn_in_a_model_call(store: MessageStore) -> None:
    provider = FakeProvider([text_turn("never")])
    provider.gate = asyncio.Event()
    session = await make_manager(provider, store).get_or_create("cli:t", "cli")
    turn = run(session)
    await asyncio.wait_for(provider.entered.wait(), BOUND)

    await stopped(session, turn)

    history = await store.load("cli:t")
    assert shape(history) == [("user", "go"), ("assistant", STOPPED_TEXT)]
    assert history[-1][NOTICE_KEY]
    await assert_next_turn_is_normal(session, provider, store)
    assert len(provider.calls) == 2  # the stopped call is not made again


async def test_stop_ends_a_tool_call_and_marks_it_interrupted(
    store: MessageStore,
) -> None:
    started = asyncio.Event()
    provider = FakeProvider([tool_turn("hang", {})])
    manager = make_manager(provider, store, registry=hanging(started))
    session = await manager.get_or_create("cli:t", "cli")
    turn = run(session)
    await asyncio.wait_for(started.wait(), BOUND)

    await stopped(session, turn)

    history = await store.load("cli:t")
    assert [m["role"] for m in history] == ["user", "assistant", "tool", "assistant"]
    assert history[2]["content"].endswith(INTERRUPTED_RESULT)
    await assert_next_turn_is_normal(session, provider, store)


async def test_no_call_of_the_batch_starts_once_a_stop_was_asked(
    store: MessageStore,
) -> None:
    started, ran = asyncio.Event(), []

    async def stubborn() -> str:
        started.set()
        with contextlib.suppress(asyncio.CancelledError):
            await asyncio.Event().wait()
        return "done anyway"

    async def later() -> str:
        ran.append("later")
        return "ran"

    registry = ToolRegistry()
    registry.register(Tool(ToolSpec("stubborn", "", {"type": "object"}), stubborn))
    registry.register(Tool(ToolSpec("later", "", {"type": "object"}), later))
    calls = (ToolCall("c1", "stubborn", {}), ToolCall("c2", "later", {}))
    provider = FakeProvider([[Completion(text="", tool_calls=calls)]])
    manager = make_manager(provider, store, registry=registry)
    session = await manager.get_or_create("cli:t", "cli")
    turn = run(session)
    await asyncio.wait_for(started.wait(), BOUND)

    await stopped(session, turn)

    assert not ran
    history = await store.load("cli:t")
    results = [m["content"] for m in history if m["role"] == "tool"]
    assert results[0].endswith("done anyway")
    assert results[1].endswith(INTERRUPTED_RESULT)


async def test_stop_keeps_the_text_streamed_so_far(store: MessageStore) -> None:
    class Trailing(FakeProvider):
        async def stream(self, **request: Any) -> Any:
            async for event in super().stream(**request):
                if isinstance(event, Completion):
                    half.set()
                    await asyncio.Event().wait()
                yield event

    half = asyncio.Event()
    session = await make_manager(
        Trailing([text_turn("partial answer")]), store
    ).get_or_create("cli:t", "cli")
    turn = run(session)
    await asyncio.wait_for(half.wait(), BOUND)

    await stopped(session, turn)

    assert shape(await store.load("cli:t")) == [
        ("user", "go"),
        ("assistant", "partial answer"),
        ("assistant", STOPPED_TEXT),
    ]


async def test_stop_ends_a_compaction_before_the_turn(store: MessageStore) -> None:
    provider = FakeProvider([text_turn("the note")])
    provider.gate = asyncio.Event()
    compactor = Compactor(provider, "m", FixedWindow(1000), ratio=0.1, keep_recent=2)
    await store.ensure_session("cli:t", "cli")
    await store.append("cli:t", chat(12))
    manager = make_manager(provider, store, compactor=compactor)
    session = await manager.get_or_create("cli:t", "cli")
    turn = run(session)
    await asyncio.wait_for(provider.entered.wait(), BOUND)

    await stopped(session, turn)

    history = await store.load("cli:t")
    assert shape(history) == [
        *shape(chat(12)),
        ("user", "go"),
        ("assistant", STOPPED_TEXT),
    ]


async def test_stop_ends_a_forced_compaction(store: MessageStore) -> None:
    provider = FakeProvider([text_turn("the note")])
    provider.gate = asyncio.Event()
    compactor = Compactor(provider, "m", FixedWindow(1000), ratio=1.0, keep_recent=2)
    await store.ensure_session("cli:t", "cli")
    await store.append("cli:t", chat(12))
    manager = make_manager(provider, store, compactor=compactor)
    session = await manager.get_or_create("cli:t", "cli")
    compacting = asyncio.create_task(session.compact())
    await asyncio.wait_for(provider.entered.wait(), BOUND)

    assert await asyncio.wait_for(session.stop_turn(), BOUND)

    result = await asyncio.wait_for(compacting, BOUND)
    assert (result.status, result.message) == ("nothing", "stopped by the owner")
    assert shape(await store.load("cli:t")) == shape(chat(12))


async def test_stop_ends_a_turn_still_waiting_for_a_slot(store: MessageStore) -> None:
    provider = FakeProvider([text_turn("first")])
    provider.gate = asyncio.Event()
    manager = make_manager(provider, store, max_concurrent=1)
    other = run(await manager.get_or_create("cli:o", "cli"))
    await asyncio.wait_for(provider.entered.wait(), BOUND)
    session = await manager.get_or_create("cli:t", "cli")
    turn = run(session)
    await asyncio.sleep(0.05)

    await stopped(session, turn)

    assert shape(await store.load("cli:t")) == [
        ("user", "go"),
        ("assistant", STOPPED_TEXT),
    ]
    provider.gate.set()
    await asyncio.wait_for(other, BOUND)
    assert len(provider.calls) == 1


async def test_nothing_to_stop_between_turns(store: MessageStore) -> None:
    provider = FakeProvider([text_turn("a"), text_turn("b")])
    session = await make_manager(provider, store).get_or_create("cli:t", "cli")
    assert not await session.stop_turn()
    await run(session)
    assert not await session.stop_turn()
    assert (await run(session)).text == "b"


async def test_a_stop_naming_a_turn_that_is_over_does_nothing(
    store: MessageStore,
) -> None:
    provider = FakeProvider([text_turn("never")])
    provider.gate = asyncio.Event()
    session = await make_manager(provider, store).get_or_create("cli:t", "cli")
    turn = run(session)
    await asyncio.wait_for(provider.entered.wait(), BOUND)
    over = session.turn_id
    assert over
    assert await asyncio.wait_for(session.stop_turn(over), BOUND)
    await asyncio.wait_for(turn, BOUND)
    assert session.turn_id is None

    provider.entered.clear()
    after = run(session, "two")
    await asyncio.wait_for(provider.entered.wait(), BOUND)
    assert session.turn_id not in (None, over)
    assert not await asyncio.wait_for(session.stop_turn(over), BOUND)
    provider.gate.set()
    assert (await asyncio.wait_for(after, BOUND)).text == "never"


async def test_two_stops_at_once_stop_one_turn(store: MessageStore) -> None:
    started = asyncio.Event()
    provider = FakeProvider([tool_turn("hang", {})])
    manager = make_manager(provider, store, registry=hanging(started))
    session = await manager.get_or_create("cli:t", "cli")
    turn = run(session)
    queued = run(session, "next")
    await asyncio.wait_for(started.wait(), BOUND)
    provider.then(text_turn("next answered"))

    async with asyncio.timeout(BOUND):
        both = await asyncio.gather(session.stop_turn(), session.stop_turn())
        assert list(both) == [True, True]
        assert (await turn).text == STOPPED_TEXT
        assert (await queued).text == "next answered"

    notes = [m for m in await store.load("cli:t") if m.get(NOTICE_KEY)]
    assert len(notes) == 1


async def test_a_stop_as_the_turn_ends_never_ends_the_next(
    store: MessageStore,
) -> None:
    """Stop at many moments of two queued turns; the second always gets its answer."""
    for steps in range(60):
        thread = f"cli:{steps}"
        provider = FakeProvider([text_turn("a"), text_turn("b")])
        session = await make_manager(provider, store).get_or_create(thread, "cli")
        first = run(session, "one")
        second = run(session, "two")
        await asyncio.sleep(steps * 0.0005)
        if first.done():
            break
        async with asyncio.timeout(BOUND):
            cut = await session.stop_turn()
            one = await first
            two = await second
        history = await store.load(thread)
        if session_cut := (one.text == STOPPED_TEXT):
            assert two.text in ("a", "b")
        assert two.text != STOPPED_TEXT
        assert cut or not session_cut
        assert [m["content"] for m in history if m["role"] == "user"] == ["one", "two"]
        assert not unanswered_calls(history)


async def test_a_stop_while_the_answer_is_returned_changes_nothing(
    store: MessageStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    session = await make_manager(
        FakeProvider([text_turn("a"), text_turn("b")]), store
    ).get_or_create("cli:t", "cli")
    real = store.append
    stops: list[asyncio.Task[bool]] = []

    async def append(thread_key: str, messages: list[dict[str, Any]]) -> None:
        await real(thread_key, messages)
        if messages[-1]["role"] == "assistant" and not stops:
            stops.append(asyncio.create_task(session.stop_turn()))
            await asyncio.sleep(0)  # the stop is asked before the turn returns

    monkeypatch.setattr(store, "append", append)

    assert (await asyncio.wait_for(run(session, "one"), BOUND)).text == "a"
    assert not await asyncio.wait_for(stops[0], BOUND)
    assert (await asyncio.wait_for(run(session, "two"), BOUND)).text == "b"
    assert not [m for m in await store.load("cli:t") if m.get(NOTICE_KEY)]


async def test_a_stopped_turn_keeps_what_it_spent(store: MessageStore) -> None:
    started = asyncio.Event()
    call = Completion(
        text="",
        tool_calls=(ToolCall("c1", "hang", {}),),
        usage=Usage(cost=0.25),
    )
    session_factory = store._factory
    budget = Budget(session_factory, cap_usd=10.0)
    manager: SessionManager = make_manager(
        FakeProvider([[call]]), store, registry=hanging(started), budget=budget
    )
    session = await manager.get_or_create("cli:t", "cli")
    turn = run(session)
    await asyncio.wait_for(started.wait(), BOUND)

    await stopped(session, turn)

    assert (await budget.status()).spent == pytest.approx(0.25)


class Billing(FakeProvider):
    """Reports what the call has cost so far, then never finishes it."""

    async def stream(self, **request: Any) -> Any:
        yield Progress(Usage(prompt_tokens=10, cost=0.25))
        self.entered.set()
        await asyncio.Event().wait()


@pytest.mark.parametrize("during", ["turn", "compaction"])
async def test_a_cut_off_call_counts_what_it_had_used(
    store: MessageStore, during: str
) -> None:
    budget = Budget(store._factory, cap_usd=10.0)
    provider = Billing([])
    compactor = Compactor(provider, "m", FixedWindow(1000), ratio=1.0, keep_recent=2)
    await store.ensure_session("cli:t", "cli")
    await store.append("cli:t", chat(12))
    manager = make_manager(provider, store, budget=budget, compactor=compactor)
    session = await manager.get_or_create("cli:t", "cli")
    work = session.compact() if during == "compaction" else None
    turn: asyncio.Task[Any] = asyncio.create_task(work) if work else run(session)
    await asyncio.wait_for(provider.entered.wait(), BOUND)

    assert await asyncio.wait_for(session.stop_turn(), BOUND)
    result = await asyncio.wait_for(turn, BOUND)

    assert (await budget.status()).spent == pytest.approx(0.25)
    if during == "turn":
        assert (result.usage.prompt_tokens, result.usage.cost) == (10, 0.25)


async def test_a_message_the_turn_was_taking_is_not_lost(store: MessageStore) -> None:
    """A stop that lands while an injected message is being handed over waits."""
    started, finish, consuming = asyncio.Event(), asyncio.Event(), asyncio.Event()

    async def work() -> str:
        started.set()
        await finish.wait()
        return "done"

    registry = ToolRegistry()
    registry.register(Tool(ToolSpec("work", "", {"type": "object"}), work))
    provider = FakeProvider([tool_turn("work", {})])
    manager = make_manager(provider, store, registry=registry)
    session = await manager.get_or_create("cli:t", "cli")
    turn = run(session)
    await asyncio.wait_for(started.wait(), BOUND)

    async def consumed() -> None:
        consuming.set()
        await asyncio.sleep(0.2)

    handed_back: list[str] = []
    assert session.inject(
        Injected("also", consumed, lambda: handed_back.append("also"), sender="owner")
    )
    finish.set()
    await asyncio.wait_for(consuming.wait(), BOUND)

    await stopped(session, turn)

    kept = [m["content"] for m in await store.load("cli:t") if m["role"] == "user"]
    assert kept == ["go", "also"] and not handed_back


async def test_a_repeated_cancel_waits_for_a_hand_over(
    store: MessageStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A step that swallows the first cancel reaches the hand-over before the next."""
    monkeypatch.setattr("chief.persistence.stopping.STOP_STEP", 0.05)
    started = asyncio.Event()

    async def stubborn() -> str:
        started.set()
        with contextlib.suppress(asyncio.CancelledError):
            await asyncio.Event().wait()
        return "done anyway"

    registry = ToolRegistry()
    registry.register(Tool(ToolSpec("stubborn", "", {"type": "object"}), stubborn))
    provider = FakeProvider([tool_turn("stubborn", {})])
    manager = make_manager(provider, store, registry=registry)
    session = await manager.get_or_create("cli:t", "cli")
    turn = run(session)
    await asyncio.wait_for(started.wait(), BOUND)
    handed_back: list[str] = []

    async def consumed() -> None:
        await asyncio.sleep(0.2)

    assert session.inject(
        Injected("also", consumed, lambda: handed_back.append("also"), sender="owner")
    )

    await stopped(session, turn)

    kept = [m["content"] for m in await store.load("cli:t") if m["role"] == "user"]
    assert kept == ["go", "also"] and not handed_back


async def test_a_cancel_of_the_caller_is_not_swallowed(store: MessageStore) -> None:
    started = asyncio.Event()
    provider = FakeProvider([tool_turn("hang", {})])
    manager = make_manager(provider, store, registry=hanging(started))
    session = await manager.get_or_create("cli:t", "cli")
    turn = run(session)
    await asyncio.wait_for(started.wait(), BOUND)

    turn.cancel()

    with contextlib.suppress(asyncio.CancelledError):
        await asyncio.wait_for(turn, BOUND)
    assert turn.cancelled() and not session.busy
    assert not [m for m in await store.load("cli:t") if m.get(NOTICE_KEY)]
