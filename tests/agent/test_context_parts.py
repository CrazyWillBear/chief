"""What fills a chat's context, split by part (``Session.context_split``)."""

import asyncio
from typing import Any

from chief.agent.compaction import Compactor
from chief.agent.context_parts import context_parts
from chief.agent.session import Session
from chief.hooks import HookRegistry, TurnContext
from chief.persistence.store import MessageStore
from chief.provider.base import NOTE_PREFIX, ToolSpec
from chief.provider.images import (
    HOOK_KEY,
    IMAGE_TOKENS,
    IMAGES_KEY,
    INJECTED_KEY,
)
from chief.tools import Tool, ToolRegistry
from tests.agent.test_compaction import FixedWindow
from tests.agent.test_compaction_budget import budgeted
from tests.fakes import FakeProvider, text_turn

PARTS = {
    "prompt",
    "files",
    "notes",
    "tools",
    "people",
    "replies",
    "results",
    "summary",
}
NOTE = {"role": "system", "content": NOTE_PREFIX + "earlier " * 50}


def history() -> list[dict[str, Any]]:
    call = {"id": "c1", "type": "function", "function": {"name": "t"}}
    return [
        NOTE,
        {"role": "user", "content": "saved note", HOOK_KEY: True, INJECTED_KEY: True},
        {"role": "user", "content": "old question " * 100},
        {"role": "assistant", "content": None, "tool_calls": [call]},
        {"role": "tool", "tool_call_id": "c1", "content": "found " * 100},
        {"role": "assistant", "content": "answer"},
        {"role": "user", "content": "thanks"},
        {"role": "assistant", "content": "welcome"},
    ]


def tools() -> ToolRegistry:
    async def run(arguments: dict[str, Any], context: Any = None) -> str:
        return "ok"

    registry = ToolRegistry()
    registry.register(Tool(ToolSpec("load_skill", "Loads a skill.", {}), run))
    return registry


async def build(
    store: MessageStore,
    provider: FakeProvider,
    thread: str = "web:main",
    messages: list[dict[str, Any]] | None = None,
    **options: Any,
) -> Session:
    messages = history() if messages is None else messages
    await store.ensure_session(thread, "web")
    await store.append(thread, messages)
    options.setdefault(
        "compactor",
        Compactor(provider, "m", FixedWindow(1_000_000), keep_chat=1, keep_recent=1),
    )
    return Session(
        thread_key=thread,
        provider=provider,
        tools=tools(),
        store=store,
        model="m",
        system_prompt="You are chief. " * 20,
        history=list(messages),
        turn_semaphore=asyncio.Semaphore(1),
        soul_reader=lambda: "Be kind. " * 20,
        skills_reader=lambda: "- trips: plan a trip",
        **options,
    )


async def test_a_chat_with_every_part_has_every_part(store: MessageStore) -> None:
    session = await build(store, FakeProvider([]))
    parts = await session.context_split()
    assert parts is not None
    assert set(parts) == PARTS
    assert all(tokens > 0 for tokens in parts.values())
    assert parts["people"] > parts["summary"]


async def test_a_shortening_leaves_the_summary_in_place_of_the_old_messages(
    store: MessageStore,
) -> None:
    session = await build(store, FakeProvider([text_turn("short")]))
    before = await session.context_split()
    await session.compact()
    after = await session.context_split()
    assert before is not None and after is not None
    assert after["people"] < before["people"] / 10, "the old question is gone"
    assert "results" not in after
    assert 0 < after["summary"] < before["summary"]


async def test_measuring_runs_no_hook_and_calls_no_model(store: MessageStore) -> None:
    runs: list[str] = []

    async def once(turn: TurnContext) -> str:
        runs.append(turn.thread_key)
        return "remember this " * 50

    hooks = HookRegistry()
    hooks.register_pre_turn("pkg", once)
    provider = FakeProvider([text_turn("hi")])
    session = await build(store, provider, hooks=hooks, owner_only=True)
    unsent = await session.context_split()
    assert runs == [] and provider.calls == []

    await session.run_turn("go", lambda _: asyncio.sleep(0), sender="owner")
    sent = await session.context_split()
    await session.context_split()

    assert len(runs) == 1 and len(provider.calls) == 1
    assert unsent is not None and sent is not None
    assert sent["notes"] > unsent["notes"] + 100, "the block that turn was sent"


async def test_a_group_chat_near_its_budget_splits_only_its_messages(
    store: MessageStore,
) -> None:
    provider = FakeProvider([])
    session = await build(
        store, provider, thread="chat123", compactor=budgeted(provider, 1_000)
    )
    parts = await session.context_split()
    room = await session.room()
    assert parts is not None and room is not None
    assert room.limit == 1_000
    assert set(parts) == {"notes", "people", "replies", "results"}


async def test_an_empty_chat_has_no_split(store: MessageStore) -> None:
    session = await build(store, FakeProvider([]), messages=[])
    assert await session.context_split() is None


def test_only_the_photos_the_model_is_sent_are_counted() -> None:
    old = {"role": "user", "content": "old", IMAGES_KEY: ["a.png", "d.png"]}
    asked = {"role": "user", "content": "new", IMAGES_KEY: ["b.png"]}
    added = {"role": "user", "content": "more", IMAGES_KEY: ["c.png"]}
    reply = {"role": "assistant", "content": "ok"}
    people = context_parts([old, reply, asked, {**added, INJECTED_KEY: True}])["people"]
    assert 2 * IMAGE_TOKENS <= people < 2 * IMAGE_TOKENS + 100


async def test_the_first_chat_setup_text_counts_as_the_prompt_it_is_sent_in(
    store: MessageStore,
) -> None:
    counted: list[int] = []

    async def setup_note() -> str:
        counted.append(1)
        return "Ask how chief should be. " * 40

    session = await build(store, FakeProvider([text_turn("hi")]), setup_note=setup_note)
    unsent = await session.context_split()
    await session.run_turn("go", lambda _: asyncio.sleep(0), sender="owner")
    sent = await session.context_split()

    assert len(counted) == 1, "measuring is not one of the messages setup lasts for"
    assert unsent is not None and sent is not None
    assert sent["prompt"] >= unsent["prompt"] + 240
