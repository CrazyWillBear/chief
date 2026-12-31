"""How a forced compaction ends, and what a message queued behind it is told."""

import asyncio
import json
from pathlib import Path
from typing import Any

import pytest

from chief.agent.compaction import Compactor
from chief.agent.compaction_keep import TRIM_MARK
from chief.agent.manager import SessionManager
from chief.agent.session import Session
from chief.persistence.store import MessageStore
from chief.provider.base import ProviderError
from chief.tools import ToolRegistry
from chief.web.view import find_tool_call
from tests.agent.test_compaction import FixedWindow, chat
from tests.fakes import FakeProvider, Turn, text_turn

PROMPT = Path("prompts/compaction.md")


async def session_over(
    store: MessageStore,
    script: list[Turn],
    history: list[dict[str, Any]] | None = None,
    *,
    compactor: bool = True,
) -> tuple[Session, FakeProvider]:
    history = chat(20) if history is None else history
    await store.ensure_session("t", "cli")
    await store.append("t", history)
    provider = FakeProvider(script)
    session = Session(
        thread_key="t",
        provider=provider,
        tools=ToolRegistry(),
        store=store,
        model="m",
        system_prompt="s",
        history=list(history),
        turn_semaphore=asyncio.Semaphore(1),
        compactor=Compactor(provider, "m", FixedWindow(10_000_000))
        if compactor
        else None,
    )
    return session, provider


async def test_a_compaction_reports_what_it_did(store: MessageStore) -> None:
    session, _ = await session_over(store, [text_turn("note")])
    result = await session.compact()
    assert result.status == "compacted"
    assert result.message == "compacted 40 messages into 11"
    again = await session.compact()
    assert (again.status, again.message) == ("nothing", "nothing to compact")


async def test_a_compaction_leaves_the_page_its_folded_rows(
    store: MessageStore,
) -> None:
    history = chat(20)
    session, _ = await session_over(store, [text_turn("note")], history)

    assert (await session.compact()).status == "compacted"

    assert await store.load("t") == session._messages
    shown = await store.shown("t")
    assert shown.first_id is not None
    folded = await store.shown_before("t", shown.first_id, size=100)
    assert folded.messages == history[:30]


async def test_the_page_keeps_a_long_tool_result_in_full_through_two_compactions(
    store: MessageStore,
) -> None:
    said = json.dumps({"text": "a" * 9000 + "middle" + "z" * 9000})
    call = {"id": "c1", "function": {"name": "text_owner", "arguments": said}}
    result = "b" * 9000 + "middle" + "y" * 9000
    long: list[dict[str, Any]] = [
        {"role": "assistant", "content": None, "tool_calls": [call]},
        {"role": "tool", "tool_call_id": "c1", "content": result},
    ]
    history = [*chat(20), *long]
    session, _ = await session_over(
        store, [text_turn("note"), text_turn("note two")], history
    )

    for compaction in range(2):
        assert (await session.compact()).status == "compacted"
        assert await store.load("t") == session._messages
        assert TRIM_MARK.strip() in str(session._messages)
        shown = (await store.shown("t")).messages
        assert [m for m in shown if m in long] == long, compaction
        assert TRIM_MARK.strip() not in str(shown)
        for message in chat(3):
            await session._commit([message])
    found = find_tool_call(await store.call_messages("t", "c1"), "c1")
    assert found == ("text_owner", json.loads(said), result)


async def test_a_failed_shortening_leaves_memory_as_the_store_has_it(
    store: MessageStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    history = chat(20)
    session, _ = await session_over(store, [text_turn("note")], history)

    async def fail(*_args: Any, **_kwargs: Any) -> None:
        raise RuntimeError("disk full")

    monkeypatch.setattr(store, "shorten", fail)
    with pytest.raises(RuntimeError):
        await session.compact()
    assert session._messages == history


async def test_a_busy_thread_is_refused_not_waited_for(store: MessageStore) -> None:
    session, provider = await session_over(store, [])
    async with session.lock:
        result = await session.compact()
    assert result.status == "busy" and "mid-turn" in result.message
    assert provider.calls == []


async def test_a_failure_and_a_missing_compactor_are_failures(
    store: MessageStore,
) -> None:
    session, _ = await session_over(store, [ProviderError("boom")])
    failed = await session.compact()
    assert failed.status == "failed" and "boom" in failed.message
    bare, _ = await session_over(store, [], compactor=False)
    assert (await bare.compact()).message == "compaction is not configured"


async def test_the_manager_reports_an_unknown_thread_as_a_failure(
    store: MessageStore,
) -> None:
    manager = SessionManager(
        provider=FakeProvider([]),
        tools_factory=lambda thread, channel: ToolRegistry(),
        store=store,
        default_model="m",
        system_prompt="s",
        max_concurrent=1,
    )
    result = await manager.compact("no:such")
    assert (result.status, result.message) == ("failed", "no such thread: no:such")


async def test_a_message_queued_behind_a_compaction_is_told_why_it_waits(
    store: MessageStore,
) -> None:
    session, provider = await session_over(
        store, [text_turn("note"), text_turn("the reply")]
    )
    provider.gate = asyncio.Event()  # holds the note call, and so the lock
    told = asyncio.Event()
    told_count = []

    async def on_compact() -> None:
        told_count.append(1)
        told.set()

    compaction = asyncio.create_task(session.compact())
    await provider.entered.wait()
    turn = asyncio.create_task(
        session.run_turn(
            "hello", lambda _: asyncio.sleep(0), "owner", on_compact=on_compact
        )
    )
    await asyncio.wait_for(told.wait(), 5)
    assert not turn.done()  # still waiting its turn behind the compaction
    provider.gate.set()
    assert (await compaction).status == "compacted"
    assert (await turn).text == "the reply"
    assert told_count == [1]


async def test_a_message_is_told_nothing_when_no_compaction_holds_the_thread(
    store: MessageStore,
) -> None:
    session, _ = await session_over(store, [text_turn("the reply")])
    told = []

    async def on_compact() -> None:
        told.append(1)

    await session.run_turn(
        "hello", lambda _: asyncio.sleep(0), "owner", on_compact=on_compact
    )
    assert told == []
