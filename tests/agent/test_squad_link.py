"""The manager's squad seam: a refused delete, the prompt block, member turns."""

import asyncio
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager

import pytest

from chief.agent.manager import SessionManager
from chief.agent.squad_link import STOPPED_TEXT, DeleteRefusedError, NoSquads
from chief.persistence.session_files import session_dir
from chief.persistence.store import MessageStore
from chief.provider.base import ToolSpec
from chief.tools import Tool, ToolRegistry
from tests.fakes import FakeProvider, text_turn, tool_turn

MEMBERS = frozenset({"web:a", "web:c"})


class Link(NoSquads):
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

    async def is_member(self, thread_key: str) -> bool:
        return thread_key in MEMBERS

    async def stop_text(self, thread_key: str) -> str | None:
        return STOPPED_TEXT if thread_key in self.held else None


def make_manager(
    store: MessageStore,
    provider: FakeProvider,
    *,
    max_concurrent: int = 4,
    max_members: int | None = None,
    tools: ToolRegistry | None = None,
) -> SessionManager:
    return SessionManager(
        provider=provider,
        tools_factory=lambda thread, channel: tools or ToolRegistry(),
        store=store,
        default_model="m",
        system_prompt="s",
        max_concurrent=max_concurrent,
        max_concurrent_members=max_members,
    )


async def ignore(text: str) -> None: ...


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


async def test_a_change_mid_turn_reaches_the_prompt_only_from_the_next_turn(
    store: MessageStore,
) -> None:
    link, tools = Link(), ToolRegistry()

    async def change() -> str:
        link.text = "BLOCK-TWO"
        return "changed"

    tools.register(Tool(ToolSpec("change", "", {}), change))
    provider = FakeProvider([tool_turn("change", {}), text_turn("a"), text_turn("b")])
    manager = make_manager(store, provider, tools=tools)
    manager.set_squads(link)
    session = await manager.get_or_create("web:a", "web")
    await session.run_turn("one", ignore, "owner")
    await session.run_turn("two", ignore, "owner")
    before, same_turn, after = (call[0]["content"] for call in provider.calls)
    assert "BLOCK-ONE" in before and same_turn == before
    assert "BLOCK-TWO" in after


async def test_members_have_their_own_turn_cap_apart_from_the_global_one(
    store: MessageStore,
) -> None:
    held = asyncio.Event()
    provider = FakeProvider([])
    provider.route("MEMBER-A", [text_turn("a done")], hold=held)
    provider.route("MEMBER-C", [text_turn("c done")])
    provider.route("OUTSIDER", [text_turn("b done")])
    manager = make_manager(store, provider, max_concurrent=1, max_members=1)
    manager.set_squads(Link())
    member_a = await manager.get_or_create("web:a", "web")
    member_c = await manager.get_or_create("web:c", "web")
    outsider = await manager.get_or_create("web:b", "web")

    first = asyncio.create_task(member_a.run_turn("MEMBER-A hi", ignore, "owner"))
    await asyncio.wait_for(provider.entered.wait(), 5)  # A holds the member cap
    # The owner's session takes the global cap, which member turns don't use.
    await asyncio.wait_for(outsider.run_turn("OUTSIDER hi", ignore, "owner"), 5)
    second = asyncio.create_task(member_c.run_turn("MEMBER-C hi", ignore, "owner"))
    await asyncio.sleep(0.05)
    assert not second.done()
    assert len(provider.calls) == 2  # C has not reached the model yet
    held.set()
    await asyncio.wait_for(asyncio.gather(first, second), 5)


def current_tool(manager: SessionManager) -> str | None:
    """The tool the web:b session is running right now, if any."""
    session = manager.peek("web:b")
    return session.current_tool if session else None


def probing(
    read: Callable[[], str | None], started: asyncio.Event, release: asyncio.Event
) -> tuple[ToolRegistry, list[str | None]]:
    """A tool that records what ``read`` sees, then waits to be released."""
    seen: list[str | None] = []

    async def probe() -> str:
        seen.append(read())
        started.set()
        await release.wait()
        return "ok"

    registry = ToolRegistry()
    registry.register(
        Tool(ToolSpec(name="probe", description="", parameters={}), probe)
    )
    return registry, seen


async def test_current_tool_is_the_call_in_flight_and_clears_after_the_turn(
    store: MessageStore,
) -> None:
    started, release = asyncio.Event(), asyncio.Event()
    provider = FakeProvider([tool_turn("probe", {}), text_turn("done")])
    registry, seen = probing(lambda: current_tool(manager), started, release)
    manager = make_manager(store, provider, tools=registry)
    session = await manager.get_or_create("web:b", "web")
    turn = asyncio.create_task(session.run_turn("go", ignore, "owner"))
    await asyncio.wait_for(started.wait(), 5)
    assert session.current_tool == "probe"
    release.set()
    await asyncio.wait_for(turn, 5)
    assert seen == ["probe"]
    assert session.current_tool is None


async def test_current_tool_clears_when_a_turn_is_cancelled_mid_call(
    store: MessageStore,
) -> None:
    started, release = asyncio.Event(), asyncio.Event()
    provider = FakeProvider([tool_turn("probe", {})])
    registry, _ = probing(lambda: current_tool(manager), started, release)
    manager = make_manager(store, provider, tools=registry)
    session = await manager.get_or_create("web:b", "web")
    turn = asyncio.create_task(session.run_turn("go", ignore, "owner"))
    await asyncio.wait_for(started.wait(), 5)
    assert session.current_tool == "probe"
    turn.cancel()
    with pytest.raises(asyncio.CancelledError):
        await turn
    assert session.current_tool is None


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
