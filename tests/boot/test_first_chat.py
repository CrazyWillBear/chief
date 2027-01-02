"""First-chat setup: which turns are asked how chief should be, and for how long (#698).

The text is pending from the boot that makes the database until the owner answers
the Soul card, saves a Soul, drops the chat or has written five messages in it.
"""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path

import pytest

from chief.adapters.base import OWNER, PEER, SYSTEM
from chief.agent.first_setup import FirstSetup
from chief.agent.inbox import Injected
from chief.agent.manager import SessionManager
from chief.daemon import App
from chief.persistence.db import init_schema, make_engine
from chief.persistence.state_dir import database_file, state_dir
from chief.persistence.store import MessageStore
from chief.provider.base import ToolCall
from chief.tools import ToolRegistry
from tests.boot.test_app import (
    Streams,
    boot,
    make_config,
    next_reply,
    read_finals,
    send_frame,
    shutdown,
    web_cockpit,
    web_send,
)
from tests.fakes import FakeProvider, text_turn, tool_turn

ASK = "how they would like you to be"
SOUL = {"file": "soul", "new_text": "Be dry."}


@pytest.fixture(autouse=True)
def _instance(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.chdir(tmp_path)  # Soul and the instructions are cwd-relative


def asked(provider: FakeProvider) -> list[bool]:
    """Whether each model call's prompt asks for the setup."""
    return [ASK in str(call[0]) for call in provider.calls]


def replies(count: int) -> FakeProvider:
    return FakeProvider([text_turn("ok") for _ in range(count)])


@asynccontextmanager
async def daemon(
    tmp_path: Path, sock_path: Path, provider: FakeProvider
) -> AsyncIterator[tuple[App, Streams]]:
    app, streams = await boot(make_config(tmp_path, sock_path), provider)
    try:
        yield app, streams
    finally:
        await shutdown(app, streams)


async def say(streams: Streams, text: str = "hello", thread: str = "t1") -> str:
    send_frame(streams, text, thread=thread)
    return str((await read_finals(streams, 1))[0]["text"])


async def test_setup_waits_through_a_restart_and_stays_with_its_chat(
    tmp_path: Path, sock_path: Path
) -> None:
    async with daemon(tmp_path, sock_path, replies(0)):
        pass  # restarted before the owner wrote anything
    first, again = replies(3), replies(2)

    for provider, threads in ((first, ("t1", "t2", "t1")), (again, ("t1", "t2"))):
        async with daemon(tmp_path, sock_path, provider) as (_, streams):
            for thread in threads:
                await say(streams, thread=thread)

    assert asked(first) == [True, False, True]
    assert asked(again) == [True, False]


async def test_five_messages_end_it_when_the_owner_ignores_it(
    tmp_path: Path, sock_path: Path
) -> None:
    provider = replies(6)
    async with daemon(tmp_path, sock_path, provider) as (_, streams):
        for _ in range(6):
            await say(streams)

    assert asked(provider) == [True] * 5 + [False]
    assert not list(tmp_path.rglob("setup-pending*"))


@pytest.mark.parametrize("answer", ["yes", "no"])
async def test_an_answered_soul_card_ends_it(
    tmp_path: Path, sock_path: Path, answer: str
) -> None:
    provider = FakeProvider(
        [tool_turn("suggest_change", SOUL), text_turn("done"), text_turn("ok")]
    )
    async with daemon(tmp_path, sock_path, provider) as (_, streams):
        assert "suggest_change" in await say(streams)
        await say(streams, f"{answer} 1")
        await say(streams)

    assert asked(provider)[0] and not asked(provider)[-1]


async def test_a_card_for_the_instructions_does_not_end_it(
    tmp_path: Path, sock_path: Path
) -> None:
    change = {"file": "instructions", "new_text": "Be brief."}
    provider = FakeProvider(
        [tool_turn("suggest_change", change), text_turn("done"), text_turn("ok")]
    )
    async with daemon(tmp_path, sock_path, provider) as (_, streams):
        await say(streams)
        await say(streams, "yes 1")
        await say(streams)

    assert asked(provider)[-1]


async def test_a_soul_card_answered_on_the_web_ends_it(
    tmp_path: Path, sock_path: Path
) -> None:
    provider = FakeProvider(
        [tool_turn("suggest_change", SOUL), *(text_turn("ok") for _ in range(3))]
    )
    async with web_cockpit(tmp_path, sock_path, provider) as (_, client, frames):
        await web_send(client, "hello")
        await next_reply(frames)
        reply = await client.post("/approve", json={"id": 1, "answer": "no"})
        assert reply.status_code == 200
        await next_reply(frames)
        await web_send(client, "again")
        await next_reply(frames)

    assert asked(provider)[0] and not asked(provider)[-1]


async def test_saving_a_soul_on_the_settings_page_ends_it(
    tmp_path: Path, sock_path: Path
) -> None:
    provider = replies(2)
    async with web_cockpit(tmp_path, sock_path, provider) as (_, client, frames):
        await web_send(client, "hello")
        await next_reply(frames)
        shown = (await client.get("/prompt-files")).json()["soul"]["text"]
        body = {"file": "soul", "text": "Mine.", "before": shown}
        assert (await client.post("/prompt-files", json=body)).status_code == 200
        await web_send(client, "again")
        await next_reply(frames)

    assert asked(provider) == [True, False]


async def test_clearing_its_chat_ends_it(tmp_path: Path, sock_path: Path) -> None:
    provider = replies(2)
    async with daemon(tmp_path, sock_path, provider) as (_, streams):
        await say(streams)
        await say(streams, "/clear")
        await say(streams)

    assert asked(provider) == [True, False]


async def test_deleting_its_chat_ends_it(tmp_path: Path, sock_path: Path) -> None:
    provider = replies(2)
    async with daemon(tmp_path, sock_path, provider) as (app, streams):
        await say(streams, thread="t1")
        [thread] = [k for k in await app.store.channels() if k.endswith("t1")]
        await app.manager.delete(thread)
        await say(streams, thread="t1")

    assert asked(provider) == [True, False]


async def test_the_terminal_is_asked_after_the_web_page_was_opened(
    tmp_path: Path, sock_path: Path
) -> None:
    provider = replies(1)
    async with daemon(tmp_path, sock_path, provider) as (app, streams):
        assert await app.manager.existing("web:main")
        await say(streams, thread="main")

    assert asked(provider) == [True]


async def test_an_instance_that_already_had_a_database_is_never_asked(
    tmp_path: Path, sock_path: Path
) -> None:
    database = database_file(tmp_path / "chief.db")
    database.parent.mkdir(parents=True)
    engine = make_engine(database)
    await init_schema(engine)
    await engine.dispose()
    provider = replies(1)

    async with daemon(tmp_path, sock_path, provider) as (_, streams):
        await say(streams)

    assert asked(provider) == [False]


async def test_a_marker_that_cannot_be_used_stops_neither_boot_nor_turn(
    tmp_path: Path, sock_path: Path
) -> None:
    (state_dir(tmp_path / "chief.db") / "setup-pending.json").mkdir(parents=True)
    provider = replies(1)

    async with daemon(tmp_path, sock_path, provider) as (_, streams):
        await say(streams)

    assert asked(provider) == [False]
    # Unwritable while pending: it still counts and ends, in memory alone.
    (tmp_path / "file").write_text("")
    setup = FirstSetup(tmp_path / "file" / "under")
    setup.begin()
    assert setup.wrote("a") and not setup.wrote("b")
    setup.end()
    assert not setup.wrote("a")


async def ignore(_delta: str) -> None:
    pass


def manager_of(
    tmp_path: Path, store: MessageStore, provider: FakeProvider
) -> SessionManager:
    setup = FirstSetup(tmp_path)
    setup.begin()
    return SessionManager(
        provider=provider,
        tools_factory=lambda thread, channel: ToolRegistry(),
        store=store,
        default_model="m",
        system_prompt="base",
        max_concurrent=1,
        audience=lambda _channel, thread: thread != "group",
        setup=setup,
    )


async def test_only_the_owners_own_turn_alone_with_chief_claims_it(
    tmp_path: Path, store: MessageStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    provider = replies(6)
    manager = manager_of(tmp_path, store, provider)

    async def is_member(thread: str) -> bool:
        return thread == "member"

    monkeypatch.setattr(manager, "is_member", is_member)
    turns = [
        ("group", OWNER),
        ("scheduled", SYSTEM),
        ("member", OWNER),
        ("mine", PEER),
        ("mine", OWNER),
        ("mine", SYSTEM),
    ]
    for thread, sender in turns:
        session = await manager.get_or_create(thread, "web")
        await session.run_turn("hello", ignore, sender)

    assert asked(provider) == [False, False, False, False, True, False]


async def test_a_message_sent_into_a_running_turn_counts_as_one_of_the_five(
    tmp_path: Path, store: MessageStore
) -> None:
    call = ToolCall(id="c1", name="nothing", arguments={})
    provider = FakeProvider(
        [tool_turn(call.name, {}), *(text_turn("ok") for _ in range(5))]
    )
    manager = manager_of(tmp_path, store, provider)
    session = await manager.get_or_create("mine", "web")

    async def nothing() -> None:
        pass

    async def type_more(_call: ToolCall) -> None:
        more = Injected("more", nothing, lambda: None, sender=OWNER)
        assert session.inject(more)

    await session.run_turn("hello", ignore, OWNER, on_tool=type_more)
    for _ in range(4):
        await session.run_turn("hello", ignore, OWNER)

    # Two calls in the first turn, then messages three to six.
    assert asked(provider) == [True] * 5 + [False]
