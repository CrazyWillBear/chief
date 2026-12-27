"""Squads through the real daemon: the dispatcher, the socket, the web routes.

Only the model and the device transports are faked. ``/squad`` arrives the way
an owner sends it, and every route that can delete a leader is tried.
"""

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import httpx
import pytest

from chief.adapters.base import Message
from chief.boot.app import App
from chief.persistence.squads import SquadStore
from chief.socket_client import send_once
from tests.boot.test_app import web_cockpit
from tests.fakes import FakeProvider, text_turn, tool_turn
from tests.peers.test_peers import (
    OWNER_HANDLE,
    STRANGER,
    Ticks,
    mail_in,
    owner,
    running,
)

CHOICES = ("/squad leader site a", "<new name>", "/squad delete site")


async def state(app: App) -> dict[str, tuple[str, list[str]]]:
    """The squad rows themselves, read past the service."""
    squads = await SquadStore(app.store._factory).all()
    return {s.name: (s.leader, list(s.members)) for s in squads}


async def threads(app: App) -> set[str]:
    return {row["thread"] for row in await app.store.list_sessions()}


async def on_web(app: App, text: str, thread: str = "web:lead") -> str:
    """Send a command on a web thread; its answer is a ``command`` hub frame."""
    frames = app.hub.listen(thread)
    try:
        await app.dispatcher.handle(owner("web", thread, text))
        answers = []
        while not frames.empty():
            frame = frames.get_nowait()
            if frame["type"] == "command":
                answers.append(str(frame["text"]))
        return "\n".join(answers)
    finally:
        app.hub.drop(frames)


@asynccontextmanager
async def squad_of_two(
    tmp_path: Path, sock_path: Path, provider: FakeProvider, **overrides: Any
) -> AsyncIterator[App]:
    """A daemon with squad ``site``: web:lead leading web:a."""
    async with running(tmp_path, sock_path, provider, **overrides) as (app, _, _web):
        for thread in ("web:lead", "web:a"):
            await app.store.ensure_session(thread, "web")
        await on_web(app, "/squad new site")
        await on_web(app, "/squad add site a")
        yield app


@pytest.mark.parametrize("surface", ["web", "imessage", "terminal"])
async def test_every_verb_works_on_every_channel(
    tmp_path: Path, sock_path: Path, surface: str
) -> None:
    provider = FakeProvider([text_turn("on it")])
    async with running(tmp_path, sock_path, provider) as (app, device, _):
        for thread in ("web:lead", "web:a"):
            await app.store.ensure_session(thread, "web")

        async def say(text: str) -> str:
            if surface == "web":
                return await on_web(app, text, "web:elsewhere")
            if surface == "terminal":
                return await send_once(str(sock_path), "t", text, read_timeout=5)
            sent = len(device.sent)
            await app.dispatcher.handle(owner("imessage", OWNER_HANDLE, text))
            return "\n".join(reply for _, reply in device.sent[sent:])

        ticks = Ticks(app)
        assert "created" in await say("/squad new site --leader lead")
        assert "joined" in await say("/squad add site a")
        assert "new session" in await say(
            "/squad add site api --model v/opus --effort high"
        )
        assert "led by lead; members: a, api" in await say("/squad list")
        assert "shop" in await say("/squad rename site shop")
        assert "a now leads" in await say("/squad leader shop a")
        await ticks.wait("web:a")
        assert await state(app) == {"shop": ("web:a", ["web:api", "web:lead"])}
        assert "left" in await say("/squad remove shop lead")
        assert "--effort" in await say("/squad add shop b --speed 9")
        assert "deleted" in await say("/squad delete shop --sessions")
        assert await state(app) == {}
        assert "web:api" not in await threads(app)
        assert {"web:lead", "web:a"} <= await threads(app)


async def test_stranger_and_terminal_threads_are_refused(
    tmp_path: Path, sock_path: Path
) -> None:
    async with squad_of_two(tmp_path, sock_path, FakeProvider([])) as app:
        for thread in (STRANGER, "cli:a", "main"):
            assert "error" in await on_web(app, f"/squad add site {thread}")
        for thread in (STRANGER, "cli:a"):
            assert "error" in await on_web(app, f"/squad leader site {thread}")
        assert await state(app) == {"site": ("web:lead", ["web:a"])}


async def test_a_schedules_text_cannot_change_squads(
    tmp_path: Path, sock_path: Path
) -> None:
    async with squad_of_two(tmp_path, sock_path, FakeProvider([])) as app:
        await app.dispatcher.handle(
            Message("web", "system", "web:lead", "/squad delete site")
        )
        assert await state(app) == {"site": ("web:lead", ["web:a"])}


async def test_no_route_deletes_a_leader_with_members(
    tmp_path: Path, sock_path: Path
) -> None:
    provider = FakeProvider(
        [
            tool_turn("session", {"action": "delete", "thread_key": "web:lead"}),
            text_turn("it refused"),
        ]
    )
    async with squad_of_two(
        tmp_path, sock_path, provider, gate_approved=("session",)
    ) as app:
        await app.store.ensure_session("web:spare", "web")
        await app.dispatcher.handle(owner("web", "web:main", "delete web:lead"))
        [result] = [
            str(m["content"])
            for m in await app.store.load("web:main")
            if m["role"] == "tool"
        ]
        removed = await on_web(app, "/squad remove site lead", "web:main")
        assert "error" in removed and all(choice in removed for choice in CHOICES)
        # An outside session may not delete a squad's session at all.
        assert "error" in result and "leader, web:lead" in result
        pruned = await on_web(app, "/prune", "web:main")
        assert pruned == "pruned 1 web buffer(s), kept 2 in squads"
        assert "web:spare" not in await threads(app)
        assert await state(app) == {"site": ("web:lead", ["web:a"])}
        assert {"web:lead", "web:a"} <= await threads(app)


async def test_the_web_route_refuses_a_leader_with_members(
    tmp_path: Path, sock_path: Path
) -> None:
    async with web_cockpit(tmp_path, sock_path, FakeProvider([])) as (app, client, _):

        async def delete(thread: str) -> httpx.Response:
            return await client.post("/delete", json={"thread": thread})

        for thread in ("web:lead", "web:a"):
            await app.store.ensure_session(thread, "web")
        await on_web(app, "/squad new site")
        await on_web(app, "/squad add site a")
        response = await delete("web:lead")
        assert response.status_code == 409
        assert all(choice in response.text for choice in CHOICES)
        assert "web:lead" in await threads(app)
        # The last member's session goes, and the squad with it.
        assert (await delete("web:a")).status_code == 200
        assert await state(app) == {}
        assert (await delete("web:lead")).status_code == 200


async def test_a_new_leader_runs_on_its_model_and_hears_about_the_squad(
    tmp_path: Path, sock_path: Path
) -> None:
    provider = FakeProvider([text_turn("got it")])
    async with squad_of_two(tmp_path, sock_path, provider) as app:
        ticks = Ticks(app)
        reply = await on_web(app, "/squad leader site boss --model v/big --effort high")
        assert reply.startswith("boss (new session) now leads squad site")
        await ticks.wait("web:boss")
        assert provider.models == ["v/big"]
        assert provider.samplings[0].effort == "high"
        first = await mail_in(app, "web:boss")
        assert len(first) == 1
        assert "from chief]" in first[0]["content"]
        assert "You now lead squad site" in first[0]["content"]
        assert "web:a, web:lead" in first[0]["content"]
        assert await state(app) == {"site": ("web:boss", ["web:a", "web:lead"])}


async def test_the_prompt_follows_roles_and_members_without_a_wake(
    tmp_path: Path, sock_path: Path
) -> None:
    provider = FakeProvider([text_turn(str(n)) for n in range(6)])

    async def prompt(app: App, thread: str) -> str:
        await app.dispatcher.handle(Message("web", "system", thread, "hi"))
        return str(provider.calls[-1][0]["content"])

    async with squad_of_two(tmp_path, sock_path, provider) as app:
        leader = await prompt(app, "web:lead")
        assert "Your role: leader" in leader and "Members: web:a\n" in leader
        await on_web(app, "/squad add site b")
        await on_web(app, "/squad remove site a")
        assert len(provider.calls) == 1  # joins and leaves wake nobody
        assert await app.store.unread_threads() == []
        assert "Members: web:b\n" in await prompt(app, "web:lead")
        assert "<squad>" not in await prompt(app, "web:a")

        ticks = Ticks(app)
        await on_web(app, "/squad leader site b")
        await ticks.wait("web:b")
        demoted = await prompt(app, "web:lead")
        assert "Your role: member" in demoted and "Leader: web:b\n" in demoted
        assert "Your role: leader" in await prompt(app, "web:b")


async def test_squads_survive_a_restart(tmp_path: Path, sock_path: Path) -> None:
    async with squad_of_two(tmp_path, sock_path, FakeProvider([])) as app:
        await on_web(app, "/squad add site made")
    async with running(tmp_path, sock_path, FakeProvider([])) as (app, _, _web):
        assert await state(app) == {"site": ("web:lead", ["web:a", "web:made"])}
        refused = await on_web(app, "/squad remove site lead")
        assert "still has members" in refused
        deleted = await on_web(app, "/squad delete site --sessions")
        assert deleted.endswith("made for it: made")
        assert {"web:lead", "web:a"} <= await threads(app)
        assert "web:made" not in await threads(app)


async def test_deleting_the_squad_from_its_own_created_leader(
    tmp_path: Path, sock_path: Path
) -> None:
    async with running(tmp_path, sock_path, FakeProvider([])) as (app, _, _web):
        await on_web(app, "/squad new site --leader boss", "web:main")
        reply = await asyncio.wait_for(
            on_web(app, "/squad delete site --sessions", "web:boss"), 5
        )
        assert reply.endswith("made for it: boss")
        assert "web:boss" not in await threads(app)
