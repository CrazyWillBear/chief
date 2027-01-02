"""Only the first chat of a fresh install is onboarding (#684)."""

from pathlib import Path

from chief.adapters.base import OWNER
from chief.agent.manager import SessionManager
from chief.persistence.store import MessageStore
from chief.tools import ToolRegistry
from tests.boot.test_app import (
    boot,
    make_config,
    read_finals,
    send_frame,
    shutdown,
)
from tests.fakes import FakeProvider, text_turn

ASK = "how they would like you to be"


async def ignore(_delta: str) -> None:
    pass


async def test_only_the_first_chat_is_asked_how_chief_should_be(
    tmp_path: Path, sock_path: Path
) -> None:
    provider = FakeProvider([text_turn("hi"), text_turn("hi"), text_turn("hi")])
    app, streams = await boot(make_config(tmp_path, sock_path), provider)
    try:
        for thread in ("t1", "t2", "t1"):
            send_frame(streams, "hello", thread=thread)
            await read_finals(streams, 1)
    finally:
        await shutdown(app, streams)
    first, second, again = (str(call[0]) for call in provider.calls)
    assert ASK in first
    assert ASK not in second
    assert ASK in again  # the onboarding conversation keeps it until a restart


async def test_a_chat_other_people_read_does_not_take_the_onboarding(
    store: MessageStore,
) -> None:
    provider = FakeProvider([text_turn("hi"), text_turn("hi")])
    manager = SessionManager(
        provider=provider,
        tools_factory=lambda thread, channel: ToolRegistry(),
        store=store,
        default_model="m",
        system_prompt="base",
        first_chat_note=" ONBOARD",
        max_concurrent=1,
        audience=lambda _channel, thread: thread == "mine",
    )
    for thread in ("group", "mine"):
        session = await manager.get_or_create(thread, "web")
        await session.run_turn("hello", ignore, OWNER)

    group, mine = (str(call[0]) for call in provider.calls)
    assert "ONBOARD" not in group
    assert "ONBOARD" in mine
