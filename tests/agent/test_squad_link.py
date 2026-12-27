"""The manager's squad seam: a refused delete and the per-turn prompt block."""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

import pytest

from chief.agent.manager import SessionManager
from chief.agent.squad_link import DeleteRefusedError
from chief.persistence.session_files import session_dir
from chief.persistence.store import MessageStore
from chief.tools import ToolRegistry
from tests.fakes import FakeProvider, text_turn


class Link:
    text = "BLOCK-ONE"

    def __init__(self) -> None:
        self.held: set[str] = set()

    @asynccontextmanager
    async def deleting(self, thread_key: str) -> AsyncIterator[None]:
        if thread_key == "web:lead":
            raise DeleteRefusedError("it leads a squad")
        yield

    async def block(self, thread_key: str) -> str:
        return self.text

    async def grouped(self) -> set[str]:
        return {"web:lead"}

    async def stopped(self, thread_key: str) -> bool:
        return thread_key in self.held


def make_manager(store: MessageStore, provider: FakeProvider) -> SessionManager:
    return SessionManager(
        provider=provider,
        tools_factory=lambda thread, channel: ToolRegistry(),
        store=store,
        default_model="m",
        system_prompt="s",
        max_concurrent=4,
    )


async def test_a_refused_delete_changes_nothing(store: MessageStore) -> None:
    manager = make_manager(store, FakeProvider([]))
    manager.set_squads(Link())
    await manager.set_model("web:lead", "web", "v/x")
    await store.append("web:lead", [{"role": "user", "content": "hi"}])
    session = manager.peek("web:lead")
    with pytest.raises(DeleteRefusedError):
        await manager.delete("web:lead")
    assert await store.load("web:lead") == [{"role": "user", "content": "hi"}]
    assert session_dir("web:lead").is_dir()
    assert manager.peek("web:lead") is session
    assert await manager.grouped() == {"web:lead"}


async def test_the_squad_block_is_read_again_every_turn(store: MessageStore) -> None:
    provider = FakeProvider([text_turn("a"), text_turn("b")])
    manager = make_manager(store, provider)
    session = await manager.get_or_create("web:a", "web")
    link = Link()
    manager.set_squads(link)  # attached after the session was made

    async def ignore(text: str) -> None: ...

    await session.run_turn("one", ignore, "owner")
    link.text = "BLOCK-TWO"
    await session.run_turn("two", ignore, "owner")
    first, second = (call[0]["content"] for call in provider.calls)
    assert "BLOCK-ONE" in first
    assert "BLOCK-TWO" in second and "BLOCK-ONE" not in second


async def test_a_fresh_schedule_leaves_a_stopped_members_transcript(
    store: MessageStore,
) -> None:
    manager = make_manager(store, FakeProvider([]))
    link = Link()
    link.held.add("web:a")
    manager.set_squads(link)
    for thread in ("web:a", "web:b"):
        await store.append(thread, [{"role": "user", "content": "old"}])

    assert await manager.refresh("web:a") is False
    assert await store.load("web:a") == [{"role": "user", "content": "old"}]
    assert await manager.refresh("web:b") is True
    assert await store.load("web:b") == []
