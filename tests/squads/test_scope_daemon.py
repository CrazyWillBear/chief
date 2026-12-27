"""Squad scope through the real daemon: view-only members and who reaches whom.

A real dispatcher, router, gate, tools and database; only the model and the
device transports are faked.
"""

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import pytest

from chief.adapters.base import Message
from chief.agent.restart_gate import NullTicket
from chief.boot.app import App
from chief.bus import Event
from tests.fakes import FakeProvider, text_turn, tool_turn
from tests.peers.test_peers import called, owner, user_texts
from tests.squads.test_squad_daemon import on_web, squad_of_two

LEADER = "web:lead"
TOOLS = ("send_msg", "session", "schedule", "monitor", "read_file", "spawn_agent")


@asynccontextmanager
async def squad(
    tmp_path: Path, sock_path: Path, provider: FakeProvider
) -> AsyncIterator[App]:
    """Squad ``site`` (web:lead over web:a and web:b), and web:other outside it."""
    async with squad_of_two(
        tmp_path, sock_path, provider, gate_approved=TOOLS, skills_dir=tmp_path / "sk"
    ) as app:
        await on_web(app, "/squad add site b")
        await app.store.ensure_session("web:other", "web")
        yield app


async def use(
    app: App, provider: FakeProvider, thread: str, tool: str, **args: Any
) -> str:
    """Have a thread's turn, started by a wake, call one tool; its result."""
    provider._script[:0] = [tool_turn(tool, args), text_turn("ok")]
    await app.dispatcher.handle(Message("web", "system", thread, "go"))
    results = [m for m in await app.store.load(thread) if m["role"] == "tool"]
    return str(results[-1]["content"])


@pytest.mark.parametrize("channel", ["web", "cli", "imessage"])
async def test_owner_text_to_a_member_is_refused_on_every_channel(
    tmp_path: Path, sock_path: Path, channel: str
) -> None:
    provider = FakeProvider([])
    async with squad(tmp_path, sock_path, provider) as app:
        published: list[Event] = []

        async def record(event: Event) -> None:
            published.append(event)

        app.bus.subscribe(record)
        frames = app.hub.listen("web:a")
        await app.dispatcher.handle(owner(channel, "web:a", "do this instead"))
        frame = frames.get_nowait()
        assert frame["type"] == "command" and LEADER in str(frame["text"])
        assert frame["command"] == "do this instead"
        assert await app.store.load("web:a") == []
        assert provider.calls == [] and published == []


async def test_a_running_member_takes_no_interrupt(
    tmp_path: Path, sock_path: Path
) -> None:
    provider = FakeProvider([])
    hold = asyncio.Event()
    provider.route("MEMBER-WORK", [text_turn("done")], hold=hold)
    async with squad(tmp_path, sock_path, provider) as app:
        # A wake, as a schedule or monitor sends it: that still runs a turn.
        turn = asyncio.create_task(
            app.dispatcher.handle(Message("web", "system", "web:a", "MEMBER-WORK"))
        )
        await called(provider, "MEMBER-WORK")
        handed_back: list[Message] = []
        taken = await app.dispatcher.try_inject(
            owner("web", "web:a", "stop that"), lambda m, _t: handed_back.append(m)
        )
        hold.set()
        await turn
        assert not taken and handed_back == []
        [only] = await user_texts(app, "web:a")
        assert "MEMBER-WORK" in only


async def test_a_members_commands_work_but_a_skill_is_refused(
    tmp_path: Path, sock_path: Path
) -> None:
    skill = tmp_path / "sk" / "brief" / "SKILL.md"
    skill.parent.mkdir(parents=True)
    skill.write_text("---\nname: brief\ndescription: d\n---\nWrite a brief.\n")
    provider = FakeProvider([text_turn("briefed")])
    async with squad(tmp_path, sock_path, provider) as app:
        assert "model set to v/x" in await on_web(app, "/model v/x", "web:a")
        assert LEADER in await on_web(app, "/brief now", "web:a")
        assert await app.store.load("web:a") == [] and provider.calls == []
        await on_web(app, "/brief now", LEADER)  # it is a real skill
        assert len(provider.calls) == 1


async def test_a_session_that_left_takes_owner_text_again(
    tmp_path: Path, sock_path: Path
) -> None:
    provider = FakeProvider([text_turn("hello")])
    async with squad(tmp_path, sock_path, provider) as app:
        await on_web(app, "/squad remove site a")
        await app.dispatcher.handle(owner("web", "web:a", "hi"))
        [said] = await user_texts(app, "web:a")
        assert said.endswith("hi")


async def test_owner_text_replayed_into_a_member_is_refused(
    tmp_path: Path, sock_path: Path
) -> None:
    provider = FakeProvider([])
    async with squad(tmp_path, sock_path, provider) as app:
        await app.dispatcher.replay(owner("web", "web:a", "queued"), NullTicket())
        assert await app.store.load("web:a") == [] and provider.calls == []
