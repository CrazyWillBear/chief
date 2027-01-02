"""A turn the model refuses as too long is shortened and sent once more."""

import asyncio
import json
from pathlib import Path
from typing import Any

import pytest

from chief.adapters.base import OWNER
from chief.agent.compaction_keep import TRIM_MARK
from chief.agent.loop import run_turn
from chief.agent.manager import SessionManager
from chief.agent.session import Session
from chief.hooks.pretool import CURRENT_TURN
from chief.persistence.store import MessageStore
from chief.provider.base import (
    NOTE_PREFIX,
    Completion,
    ProviderError,
    ToolCall,
    ToolSpec,
    is_note,
)
from chief.tools import Tool, ToolRegistry
from tests.agent.test_compaction import chat
from tests.fakes import FakeProvider, Turn
from tests.test_autocompact_command import manager_for

TOO_LONG = ProviderError("HTTP 400: prompt is too long: 250000 tokens")
LONG = "x" * 40_000


def said(text: str) -> list[Any]:
    return [Completion(text=text)]


def acts() -> list[Any]:
    return [Completion(text="", tool_calls=(ToolCall("c1", "act", {}),))]


def _acting(result: str, ran: list[list[dict[str, Any]]]) -> ToolRegistry:
    """A side-effect tool; ``ran`` gets the turn so far at each run of it."""

    async def act(n: int = 0) -> str:
        turn = CURRENT_TURN.get()
        assert turn is not None
        ran.append(turn.messages[turn.start :])
        return result

    registry = ToolRegistry()
    registry.register(Tool(ToolSpec("act", "acts", {"type": "object"}), act))
    return registry


async def _run(
    store: MessageStore,
    home: Path,
    script: list[Turn],
    *,
    history: int = 30,
    result: str = "done",
) -> tuple[SessionManager, FakeProvider, list[list[dict[str, Any]]]]:
    """A chat with ``history`` messages, a side-effect tool and a scripted model."""
    ran: list[list[dict[str, Any]]] = []
    await store.ensure_session("web:a", "web")
    if history:
        await store.append("web:a", chat(history))
    provider = FakeProvider(script)
    manager = manager_for(store, home, provider=provider, tools=_acting(result, ran))
    return manager, provider, ran


async def _say(manager: SessionManager) -> str:
    async def drop(text: str) -> None:
        pass

    session = await manager.get_or_create("web:a", "web")
    return (await session.run_turn("go please", drop, OWNER)).text


def _size(request: list[dict[str, Any]]) -> int:
    return len(json.dumps(request))


async def test_a_refused_request_is_shortened_and_sent_again(
    store: MessageStore, tmp_path: Path
) -> None:
    manager, provider, _ = await _run(
        store, tmp_path, [TOO_LONG, said("note"), said("hello")]
    )

    assert await _say(manager) == "hello"

    refused, _note, retried = provider.calls
    assert _size(retried) < _size(refused)
    assert is_note(retried[1])
    stored = await store.load("web:a")
    assert is_note(stored[0])
    assert [m["content"] for m in stored[-2:]][1] == "hello"


async def test_a_tool_that_ran_before_the_refusal_is_not_run_again(
    store: MessageStore, tmp_path: Path
) -> None:
    manager, provider, ran = await _run(
        store, tmp_path, [acts(), TOO_LONG, said("note"), said("hello")]
    )

    assert await _say(manager) == "hello"

    assert len(ran) == 1
    retried = provider.calls[-1]
    assert [m["content"] for m in retried if m["role"] == "tool"] == ["done"]
    assert _size(retried) < _size(provider.calls[1])


async def test_a_tool_after_a_shortening_still_sees_where_its_turn_began(
    store: MessageStore, tmp_path: Path
) -> None:
    manager, _, ran = await _run(
        store, tmp_path, [TOO_LONG, said("note"), acts(), said("hello")]
    )

    assert await _say(manager) == "hello"

    assert "go please" in ran[0][0]["content"]
    assert [m["role"] for m in ran[0]] == ["user", "assistant"]


async def test_a_long_turn_keeps_every_call_it_made(
    store: MessageStore, tmp_path: Path
) -> None:
    # Far more tool steps than a compaction usually keeps word for word.
    steps: list[Turn] = [
        [Completion(text="", tool_calls=(ToolCall(f"c{n}", "act", {"n": n}),))]
        for n in range(15)
    ]
    manager, provider, ran = await _run(
        store, tmp_path, [*steps, TOO_LONG, said("note"), said("hello")]
    )

    assert await _say(manager) == "hello"

    assert len(ran) == 15
    retried = provider.calls[-1]
    assert [m["tool_call_id"] for m in retried if m["role"] == "tool"] == [
        f"c{n}" for n in range(15)
    ]
    assert _size(retried) < _size(provider.calls[-3])


@pytest.mark.parametrize("noted", [False, True], ids=["fresh", "after a note"])
async def test_a_turn_with_nothing_older_has_its_tool_output_trimmed(
    store: MessageStore, tmp_path: Path, noted: bool
) -> None:
    script: list[Turn] = [acts(), TOO_LONG, said("hello")]
    manager, provider, ran = await _run(store, tmp_path, script, history=0, result=LONG)
    note = [{"role": "system", "content": NOTE_PREFIX + "earlier"}] if noted else []
    if note:
        await store.append("web:a", note)

    assert await _say(manager) == "hello"

    assert len(ran) == 1
    _, refused, retried = provider.calls  # no call wrote a note
    assert _size(retried) < _size(refused)
    assert retried[1:-3] == note
    assert [m["role"] for m in retried[-3:]] == ["user", "assistant", "tool"]
    assert TRIM_MARK in retried[-1]["content"]
    # The chat stays shortened, and the page still has the whole output.
    assert TRIM_MARK in (await store.load("web:a"))[-2]["content"]
    assert (await store.shown("web:a")).messages[-2]["content"] == LONG


async def test_a_stop_during_the_shortening_sends_no_second_request() -> None:
    provider = FakeProvider([TOO_LONG, said("unwanted")])
    stopped = False

    async def shorten(messages: list[dict[str, Any]], start: int) -> int:
        nonlocal stopped
        stopped = True
        return start

    async def stop() -> bool:
        return stopped

    async def drop(text: str) -> None:
        pass

    result = await run_turn(
        provider=provider,
        model="m",
        messages=[{"role": "user", "content": "go"}],
        tools=ToolRegistry(),
        on_delta=drop,
        stop=stop,
        shorten=shorten,
    )

    assert result.text == ""
    assert len(provider.calls) == 1


@pytest.mark.parametrize(
    ("script", "history", "result", "calls"),
    [
        ([TOO_LONG, said("note"), TOO_LONG], 30, "done", 3),
        ([acts(), TOO_LONG, TOO_LONG], 0, LONG, 3),
        ([TOO_LONG], 0, "done", 1),
        ([acts(), TOO_LONG], 0, "done", 2),
        ([ProviderError("HTTP 500: boom")], 30, "done", 1),
        ([ProviderError("HTTP 429: too many tokens per minute")], 30, "done", 1),
    ],
    ids=[
        "refused twice",
        "refused again after a trim",
        "nothing to shorten",
        "nothing to trim",
        "another error",
        "a rate limit",
    ],
)
async def test_otherwise_the_error_is_shown(
    store: MessageStore,
    tmp_path: Path,
    script: list[Turn],
    history: int,
    result: str,
    calls: int,
) -> None:
    manager, provider, _ = await _run(
        store, tmp_path, script, history=history, result=result
    )

    with pytest.raises(ProviderError) as shown:
        await _say(manager)

    assert shown.value is script[-1]
    assert len(provider.calls) == calls


@pytest.mark.parametrize(
    ("script", "history"),
    [
        ([acts(), TOO_LONG, said("note"), said("hello")], 30),
        ([acts(), TOO_LONG, said("hello")], 0),
    ],
    ids=["older messages folded", "only trimmed"],
)
async def test_the_unsaved_blocks_stay_in_front_of_the_request(
    store: MessageStore, tmp_path: Path, script: list[Turn], history: int
) -> None:
    # A squad's open tasks are sent with the turn and never stored.
    manager, provider, _ = await _run(store, tmp_path, script, history=history)
    session = Session(
        thread_key="web:a",
        provider=provider,
        tools=_acting(LONG, []),
        store=store,
        model="m",
        system_prompt="s",
        history=await store.load("web:a"),
        turn_semaphore=asyncio.Semaphore(1),
        compactor=manager.compactor,
        tasks_reader=_tasks,
    )

    async def drop(text: str) -> None:
        pass

    assert (await session.run_turn("go please", drop, OWNER)).text == "hello"

    retried = [m["content"] or "" for m in provider.calls[-1]]
    asked = next(i for i, text in enumerate(retried) if "go please" in text)
    assert retried[asked - 1] == "open task"
    assert retried.count("open task") == 1
    assert "open task" not in json.dumps(await store.load("web:a"))


async def _tasks() -> str:
    return "open task"


async def test_a_stop_set_while_shortening_before_a_call_makes_no_call() -> None:
    stopped: list[bool] = []

    async def before_call(messages: list[dict[str, Any]], start: int) -> int | None:
        stopped.append(True)
        return None

    async def stop() -> bool:
        return bool(stopped)

    async def drop(text: str) -> None:
        pass

    provider = FakeProvider([])
    await run_turn(
        provider=provider,
        model="m",
        messages=[{"role": "user", "content": "go"}],
        tools=ToolRegistry(),
        on_delta=drop,
        stop=stop,
        before_call=before_call,
    )

    assert provider.calls == []
