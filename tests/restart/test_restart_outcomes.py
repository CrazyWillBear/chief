"""A restart waits until each finished call's outcome is in its transcript.

The gate, dispatcher, session, ledger and controller are the real ones; the model
is scripted, and the exec only copies what a killed process would leave on disk.
"""

import asyncio
import contextlib
import shutil
import sqlite3
from collections.abc import AsyncIterator, Awaitable, Callable
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy.ext.asyncio import AsyncEngine

from chief.adapters.base import Message
from chief.agent.manager import SessionManager
from chief.agent.session import Session
from chief.approval_tools import CardOutcomes
from chief.approvals import ApprovalBroker
from chief.audit import AuditLog
from chief.card_surface import CardSurface
from chief.dispatch import Dispatcher
from chief.gate import GatedTools
from chief.gate_policy import GatePolicy
from chief.gate_surface import approval_parker
from chief.hub import ObserverHub
from chief.persistence.db import make_engine, make_session_factory
from chief.persistence.open_cards import OpenCardStore
from chief.persistence.store import MessageStore
from chief.provider.base import ToolSpec
from chief.provider.images import CARD_ID_KEY
from chief.restart.controller import RestartController
from chief.restart.inflight import INFLIGHT_FILE, InflightLog
from chief.restart.quiet import between_turns
from chief.tools import Tool, ToolContext, ToolRegistry
from tests.fakes import CapturingAdapter, FakeProvider, Turn, text_turn, tool_turn
from tests.restart.test_inflight import boot
from tests.test_gate import _no_blocking_card

THREAD = "cli:t"
# What a restart does, in order: every outcome is stored before the children end.
IN_ORDER = ["children end, 0 outcomes unstored", "exec"]
SOON = 5.0  # far less than the drain, which gives up and restarts anyway


async def _nothing() -> None:
    pass


async def _startable(asked: bool) -> bool:
    return True


class _Daemon:
    """One process: a chat whose ``gray`` calls are carded and ``restart`` is not."""

    def __init__(
        self, engine: AsyncEngine, state: Path, script: list[Turn], crashed: Path
    ) -> None:
        factory = make_session_factory(engine)
        self.store = MessageStore(factory)
        self.ledger = OpenCardStore(factory)
        self.provider = FakeProvider(script)
        self.inflight = InflightLog(state)
        self.approvals = ApprovalBroker(ledger=self.ledger)
        self.outcomes = CardOutcomes()
        self.execed = asyncio.Event()
        self.before_restart: Callable[[], Awaitable[None]] = _nothing
        # Calls that run until their event is set, by their text.
        self.slow: dict[str, asyncio.Event] = {}
        self._database = str(engine.url.database)
        self._state = state
        self._crashed = crashed
        self.steps: list[str] = []
        self.restart = RestartController(self._exec)
        self.restart.add_closer(self._end_children)
        self.restart.set_subagent_wait(
            lambda: "",
            0,
            answering=lambda: self.inflight.answering(),
            updating=lambda: False,
            ready=_startable,
        )
        audit = AuditLog(state / "audit.jsonl")

        def tools(thread: str, channel: str) -> GatedTools:
            return GatedTools(
                registry=self._registry(),
                policy=GatePolicy(approved={"restart"}),
                audit=audit,
                context=ToolContext(thread, channel),
                ask=_no_blocking_card,
                park=self.park,
            )

        self.manager = SessionManager(
            provider=self.provider,
            tools_factory=tools,
            store=self.store,
            default_model="m",
            system_prompt="s",
            max_concurrent=4,
            restart_gate=self.restart,
        )
        self.dispatcher = Dispatcher(
            self.manager,
            hub=ObserverHub(),
            approvals=self.approvals,
            restart=self.restart,
            inflight=self.inflight,
        )
        self.adapter = CapturingAdapter("cli")
        self.dispatcher.register(self.adapter)
        self.park = approval_parker(
            CardSurface(self.dispatcher, self.approvals),
            self.outcomes,
            self.dispatcher.deliver_outcome,
            self.restart.closing_card,
        )

    def _registry(self) -> ToolRegistry:
        registry = ToolRegistry()

        async def gray(text: str) -> str:
            if (finished := self.slow.get(text)) is not None:
                await finished.wait()
            if text == "restart":
                self.restart.request()
            return f"ran:{text}"

        async def restart() -> str:
            await self.before_restart()
            self.restart.request()
            return "restarting"

        for name, handler in (("gray", gray), ("restart", restart)):
            spec = ToolSpec(name=name, description=".", parameters={})
            registry.register(Tool(spec=spec, handler=handler))
        return registry

    async def _end_children(self) -> None:
        # Storing an outcome is what forgets its card.
        unstored = len(await self.ledger.left_open())
        self.steps.append(f"children end, {unstored} outcomes unstored")

    def _exec(self) -> None:
        """Copy the disk as an exec would leave it; this process goes on."""
        self.steps.append("exec")
        self._crashed.mkdir()
        with (
            contextlib.closing(sqlite3.connect(self._database)) as live,
            contextlib.closing(sqlite3.connect(self._crashed / "chief.db")) as copy,
        ):
            live.backup(copy)
        shutil.copy(self._state / INFLIGHT_FILE, self._crashed)
        self.execed.set()

    async def finished(self, *cards: int) -> None:
        """Wait until the calls of these cards have run."""
        async with asyncio.timeout(SOON):
            while any(self.outcomes.get(THREAD, card) is None for card in cards):
                await asyncio.sleep(0.005)

    async def approve(self, *cards: int) -> None:
        for card in cards:
            assert self.approvals.answer(card, "yes")


Start = Callable[[list[Turn]], _Daemon]


@pytest.fixture
async def start(
    engine: AsyncEngine, store: MessageStore, tmp_path: Path
) -> AsyncIterator[Start]:
    """Starts the process whose restart is tested, and stops what it leaves running."""
    before = asyncio.all_tasks()
    state = tmp_path / "state"
    state.mkdir()
    yield lambda script: _Daemon(engine, state, script, tmp_path / "crashed")
    left = asyncio.all_tasks() - before - {asyncio.current_task()}
    for task in left:
        task.cancel()
    await asyncio.gather(*left, return_exceptions=True)


async def _told_after_the_exec(tmp_path: Path) -> tuple[set[str], int]:
    """Boot on what the exec left: the results the model reads, and its turns."""
    crashed = tmp_path / "crashed"
    engine = make_engine(crashed / "chief.db")
    try:
        script: list[Turn] = [text_turn("noted") for _ in range(5)]
        again = _Daemon(engine, crashed, script, tmp_path / "unused")
        assert await again.ledger.left_open() == [], "no card is told as cut off"
        await asyncio.gather(*await boot(again.dispatcher, again.inflight))
        calls = again.provider.calls
        told = [m["content"] for m in calls[-1] if m["role"] == "tool"]
        returned = {text.splitlines()[-1] for text in told if "returned:" in text}
        return returned, len(calls)
    finally:
        await engine.dispose()


def _message(text: str) -> Message:
    return Message(channel="cli", sender="owner", thread_key=THREAD, text=text)


def _block(
    monkeypatch: pytest.MonkeyPatch,
    store: MessageStore,
    name: str,
    applies: Callable[..., bool],
) -> tuple[asyncio.Event, asyncio.Event]:
    """Stop a store method where it ``applies``: (reached, let it go on)."""
    reached, go_on = asyncio.Event(), asyncio.Event()
    real = getattr(store, name)

    async def blocked(*args: Any) -> Any:
        if applies(*args):
            reached.set()
            await go_on.wait()
        return await real(*args)

    monkeypatch.setattr(store, name, blocked)
    return reached, go_on


SPARE: list[Turn] = [text_turn("spare") for _ in range(4)]  # turns after the exec


@pytest.mark.parametrize("window", ["before it is queued", "while it is stored"])
async def test_a_restart_waits_for_the_outcomes_of_calls_that_ran_in_its_turn(
    window: str, start: Start, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    daemon = start(
        [
            tool_turn("gray", {"text": "a"}),
            tool_turn("gray", {"text": "b"}),
            tool_turn("restart", {}),
            text_turn("restarting"),
            *SPARE,
        ]
    )
    calling = False

    def delivers(*args: Any) -> bool:
        if window == "before it is queued":
            return calling  # the outcome's thread is looked up first
        return any(CARD_ID_KEY in message for message in args[1])

    method = "channel" if window == "before it is queued" else "append"
    reached, go_on = _block(monkeypatch, daemon.store, method, delivers)

    async def run_the_calls() -> None:
        nonlocal calling
        calling = True
        await daemon.approve(1, 2)
        await daemon.finished(1, 2)

    daemon.before_restart = run_the_calls
    turn = asyncio.create_task(daemon.dispatcher.handle(_message("go")))
    async with asyncio.timeout(SOON):
        await reached.wait()
        while not daemon.adapter.sent:  # the turn is over, its reply sent
            await asyncio.sleep(0.005)
    await asyncio.sleep(0.2)
    assert daemon.steps == [], "an outcome is not stored yet"

    go_on.set()
    await asyncio.wait_for(daemon.execed.wait(), SOON)
    assert daemon.steps == IN_ORDER
    await asyncio.wait_for(turn, SOON)
    ran, turns = await _told_after_the_exec(tmp_path)
    assert ran == {"ran:a", "ran:b"}
    assert turns == 1, "both outcomes are read in one turn"


@pytest.mark.parametrize("ahead", ["a message", "another outcome"])
async def test_an_outcome_is_stored_though_a_held_turn_is_ahead_of_it(
    ahead: str, start: Start, tmp_path: Path
) -> None:
    daemon = start(
        [
            tool_turn("gray", {"text": "a"}),
            tool_turn("gray", {"text": "b"}),
            tool_turn("restart", {}),
            text_turn("restarting"),
            *SPARE,
        ]
    )
    daemon.slow = {"a": asyncio.Event(), "b": asyncio.Event()}
    turn = asyncio.create_task(daemon.dispatcher.handle(_message("go")))
    daemon.before_restart = lambda: daemon.approve(1, 2)
    async with asyncio.timeout(SOON):
        while not daemon.adapter.sent:
            await asyncio.sleep(0.005)
        # The restart holds the next turn, which holds the chat.
        if ahead == "a message":
            held = asyncio.create_task(daemon.dispatcher.handle(_message("next")))
        else:
            daemon.slow["a"].set()
        session = daemon.manager.peek(THREAD)
        assert session is not None
        while not session.busy:
            await asyncio.sleep(0.005)
    await asyncio.sleep(0.05)
    assert daemon.steps == [], "a call still runs"
    assert ahead != "a message" or not held.done()

    for finished in daemon.slow.values():
        finished.set()
    await asyncio.wait_for(daemon.execed.wait(), SOON)
    assert daemon.steps == IN_ORDER
    await asyncio.wait_for(turn, SOON)
    assert await _told_after_the_exec(tmp_path) == ({"ran:a", "ran:b"}, 1)


async def _waiting(session: Session, turns: int) -> None:
    """Wait until this many turns queue for the chat."""
    async with asyncio.timeout(SOON):
        while len(session.lock._waiters or ()) < turns:
            await asyncio.sleep(0.005)


@pytest.mark.parametrize("ahead", ["held already", "behind a compaction"])
async def test_an_approved_calls_own_restart_fires_though_a_message_is_ahead(
    ahead: str, start: Start, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    daemon = start([tool_turn("gray", {"text": "restart"}), text_turn("asked"), *SPARE])
    await daemon.dispatcher.handle(_message("go"))
    session = daemon.manager.peek(THREAD)
    assert session is not None
    if ahead == "held already":
        reached, go_on = _block(
            monkeypatch, daemon.store, "channel", lambda *_: not reached.is_set()
        )
        await daemon.approve(1)
        await asyncio.wait_for(reached.wait(), SOON)
        held = asyncio.create_task(daemon.dispatcher.handle(_message("next")))
        async with asyncio.timeout(SOON):
            while not session.busy:
                await asyncio.sleep(0.005)
        go_on.set()
    else:
        async with session.lock:
            held = asyncio.create_task(daemon.dispatcher.handle(_message("next")))
            await _waiting(session, 1)
            await daemon.approve(1)
            await _waiting(session, 2)

    await asyncio.wait_for(daemon.execed.wait(), SOON)
    assert daemon.steps == IN_ORDER
    await asyncio.wait_for(held, SOON)
    assert await _told_after_the_exec(tmp_path) == ({"ran:restart"}, 1)
    assert daemon.steps == IN_ORDER, "it restarts once"


@pytest.mark.parametrize("lost", ["its chat is deleted", "its chat can't be read"])
async def test_an_approved_calls_own_restart_fires_though_its_outcome_has_no_turn(
    lost: str, start: Start, monkeypatch: pytest.MonkeyPatch
) -> None:
    daemon = start([tool_turn("gray", {"text": "restart"}), text_turn("asked"), *SPARE])
    daemon.slow = {"restart": asyncio.Event()}
    await daemon.dispatcher.handle(_message("go"))
    await daemon.approve(1)
    if lost == "its chat is deleted":
        assert await daemon.manager.delete(THREAD)
    else:

        async def unreadable(thread_key: str) -> str | None:
            raise OSError("disk full")

        monkeypatch.setattr(daemon.store, "channel", unreadable)
    daemon.slow["restart"].set()
    await asyncio.wait_for(daemon.execed.wait(), SOON)


async def test_an_outcome_stored_early_does_not_cut_off_a_reply_being_sent(
    start: Start, monkeypatch: pytest.MonkeyPatch
) -> None:
    daemon = start(
        [
            tool_turn("gray", {"text": "a"}),
            tool_turn("restart", {}),
            text_turn("restarting"),
            *SPARE,
        ]
    )
    daemon.slow = {"a": asyncio.Event()}
    daemon.before_restart = lambda: daemon.approve(1)
    sending, sent = asyncio.Event(), asyncio.Event()

    async def send(thread_key: str, text: str) -> None:
        if text == "restarting":
            sending.set()
            await sent.wait()

    monkeypatch.setattr(daemon.adapter, "send", send)
    turn = asyncio.create_task(daemon.dispatcher.handle(_message("go")))
    await asyncio.wait_for(sending.wait(), SOON)
    held = asyncio.create_task(daemon.dispatcher.handle(_message("next")))
    session = daemon.manager.peek(THREAD)
    assert session is not None
    async with asyncio.timeout(SOON):
        while not session.busy:
            await asyncio.sleep(0.005)
        daemon.slow["a"].set()
        while await daemon.ledger.left_open():
            await asyncio.sleep(0.005)
    await asyncio.sleep(0.2)
    assert daemon.steps == [], "the reply is still being sent"

    sent.set()
    await asyncio.wait_for(daemon.execed.wait(), SOON)
    assert daemon.steps == IN_ORDER
    await asyncio.wait_for(asyncio.gather(turn, held), SOON)


async def test_an_outcome_is_stored_though_its_chat_is_still_resuming(
    start: Start, tmp_path: Path
) -> None:
    daemon = start(
        [
            tool_turn("gray", {"text": "a"}),
            tool_turn("restart", {}),
            text_turn("restarting"),
            *SPARE,
        ]
    )

    async def run_the_call() -> None:
        await daemon.approve(1)
        await daemon.finished(1)

    daemon.before_restart = run_the_call
    await daemon.store.ensure_session(THREAD, "cli")
    daemon.inflight.track(THREAD, "cli", "owner", "go")
    daemon.inflight = daemon.dispatcher._inflight = InflightLog(tmp_path / "state")

    resuming = await boot(daemon.dispatcher, daemon.inflight)

    await asyncio.wait_for(daemon.execed.wait(), SOON)
    assert daemon.steps == IN_ORDER
    await asyncio.wait_for(asyncio.gather(*resuming), SOON)
    assert await _told_after_the_exec(tmp_path) == ({"ran:a"}, 1)


@pytest.mark.parametrize("ahead", ["held already", "behind a compaction"])
async def test_a_change_between_turns_does_not_hang_behind_an_approved_call(
    ahead: str, start: Start
) -> None:
    """A reload holds new turns, and a held message is ahead of an approved call's
    outcome: the change must still come (#612's case)."""
    daemon = start([tool_turn("gray", {"text": "a"}), text_turn("asked"), *SPARE])
    await daemon.dispatcher.handle(_message("go"))
    session = daemon.manager.peek(THREAD)
    assert session is not None
    with daemon.restart.outside_turn():  # something the change has to wait for
        change = asyncio.create_task(
            between_turns(
                daemon.restart, lambda: "applied", daemon.approvals.handing_over
            )
        )
        async with asyncio.timeout(SOON):
            while daemon.restart.door.is_set():
                await asyncio.sleep(0.005)
        if ahead == "held already":
            held = asyncio.create_task(daemon.dispatcher.handle(_message("next")))
            async with asyncio.timeout(SOON):
                while not session.busy:
                    await asyncio.sleep(0.005)
            await daemon.approve(1)
        else:
            async with session.lock:
                held = asyncio.create_task(daemon.dispatcher.handle(_message("next")))
                await _waiting(session, 1)
                await daemon.approve(1)
                await _waiting(session, 2)
    assert await asyncio.wait_for(change, SOON) == "applied"
    await asyncio.wait_for(held, SOON)
