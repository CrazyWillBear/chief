"""Every way to make a session or squad refuses the names chief uses itself."""

from pathlib import Path
from typing import Any

import httpx
import pytest

from chief.adapters.base import SYSTEM, Message
from chief.boot.app import App
from chief.persistence.squads import SquadStore
from tests.boot.test_app import web_cockpit
from tests.fakes import FakeProvider, text_turn, tool_turn
from tests.peers.test_peers import owner
from tests.squads.test_squad_daemon import on_web, wakes_done
from tests.squads.test_squad_tool import results

KEPT = "chief uses that name itself"
LEAD = "web:lead"


async def names(app: App) -> tuple[set[str], set[str]]:
    """Every session's key and every squad's name."""
    sessions = {row["thread"] for row in await app.store.list_sessions()}
    squads = await SquadStore(app.store._factory).all()
    return sessions, {squad.name for squad in squads}


async def site(app: App) -> None:
    """Squad ``site``: web:lead leading web:a."""
    for thread in (LEAD, "web:a"):
        await app.store.ensure_session(thread, "web")
    await on_web(app, "/squad new site --members a")


async def as_agent(app: App, thread: str = LEAD) -> str:
    """Run the scripted tool call as a turn on ``thread``; returns its result."""
    await app.dispatcher.handle(Message("web", SYSTEM, thread, "go"))
    return (await results(app, thread))[-1]


@pytest.mark.parametrize(
    "command",
    [
        "/session new Owner",
        "/session new You",
        "/session new everyone --squad site",
        "/squad new All",
        "/squad new shop --leader owner",
        "/squad new shop --leader other --members everyone",
        '/squad add site "the owner"',
        "/squad leader site owner",
        "/squad rename site everyone",
    ],
)
async def test_no_command_makes_a_session_or_squad_called_as_chief_calls_someone(
    tmp_path: Path, sock_path: Path, command: str
) -> None:
    async with web_cockpit(tmp_path, sock_path, FakeProvider([])) as (app, _, _frames):
        await site(app)
        before = await names(app)
        assert KEPT in await on_web(app, command, "web:main")
        assert await names(app) == before


@pytest.mark.parametrize(
    ("tool", "args"),
    [
        ("session", {"action": "create", "thread_key": "web:owner"}),
        ("session", {"action": "create", "thread_key": " web:The  Owner"}),
        ("session", {"action": "create", "thread_key": "Everyone"}),
        ("session", {"action": "create", "thread_key": "web:YOU"}),
        (
            "session",
            {"action": "create", "thread_key": "web:all", "channel": "imessage"},
        ),
        ("squad", {"action": "create", "name": "Owner", "message": "go"}),
        ("squad", {"action": "add", "session": "everyone", "message": "go"}),
    ],
)
async def test_no_agent_makes_a_session_or_squad_called_as_chief_calls_someone(
    tmp_path: Path, sock_path: Path, tool: str, args: dict[str, Any]
) -> None:
    provider = FakeProvider([tool_turn(tool, args), text_turn("ok")])
    async with web_cockpit(tmp_path, sock_path, provider) as (app, _, _frames):
        await site(app)
        caller = "web:main" if args["action"] == "create" else LEAD
        await app.store.ensure_session(caller, "web")
        before = await names(app)
        assert KEPT in await as_agent(app, caller)
        assert await names(app) == before


@pytest.mark.parametrize(
    ("path", "body"),
    [
        ("/send", {"thread": "web:owner", "text": "hi"}),
        ("/send", {"thread": "web:you", "text": "hi"}),
        ("/send", {"thread": "web:Everyone", "text": "/idle-compact on"}),
        ("/squads/create", {"leader": "all"}),
        ("/squads/create", {"leader": "other", "member": "owner"}),
        ("/squads/add", {"squad": "site", "session": "The Owner"}),
        ("/squads/leader", {"squad": "site", "session": "everyone"}),
    ],
)
async def test_the_page_makes_no_session_called_as_chief_calls_someone(
    tmp_path: Path, sock_path: Path, path: str, body: dict[str, str]
) -> None:
    async with web_cockpit(tmp_path, sock_path, FakeProvider([])) as (
        app,
        client,
        _frames,
    ):
        await site(app)
        before = await names(app)
        reply = await client.post(path, json=body)
        assert reply.status_code in (400, 409) and KEPT in reply.text
        assert await names(app) == before


async def sent(client: httpx.AsyncClient, thread: str) -> int:
    body = {"thread": thread, "text": "/help"}
    return (await client.post("/send", json=body)).status_code


@pytest.mark.parametrize("name", ["owner", "you"])
async def test_a_session_made_before_the_rule_still_opens_and_takes_messages(
    tmp_path: Path, sock_path: Path, name: str
) -> None:
    kept = f"web:{name}"
    again = {"action": "create", "thread_key": kept}
    mail = {"to": kept, "text": "news"}
    provider = FakeProvider([tool_turn("session", again), text_turn("ok")])
    provider.route("MAIL-GO", [tool_turn("send_msg", mail), text_turn("ok")])
    provider.route("news", [text_turn("read it")])
    provider.route("typed", [text_turn("hello")])
    async with web_cockpit(tmp_path, sock_path, provider) as (app, client, _frames):
        for thread in (kept, LEAD):
            await app.store.ensure_session(thread, "web")
        assert await sent(client, kept) == 202
        await app.dispatcher.handle(owner("web", kept, "typed"))
        opened = await client.get("/history", params={"thread": kept})
        assert [row["text"] for row in opened.json()] == ["typed", "hello"]
        assert "already exists" in await as_agent(app)
        await app.dispatcher.handle(Message("web", SYSTEM, LEAD, "MAIL-GO"))
        await wakes_done(app)
        assert "read it" in str(await app.store.load(kept))
        await on_web(app, f"/squad new site --leader {name}", "web:main")
        assert (await names(app))[1] == {"site"}


@pytest.mark.parametrize(
    ("key", "channel"),
    [("cli:owner", "cli"), ("all", "imessage"), ("owner", "imessage")],
)
async def test_another_channels_new_session_may_have_any_name(
    tmp_path: Path, sock_path: Path, key: str, channel: str
) -> None:
    args = {"action": "create", "thread_key": key, "channel": channel}
    provider = FakeProvider([tool_turn("session", args), text_turn("ok")])
    async with web_cockpit(tmp_path, sock_path, provider) as (app, _, _frames):
        assert "registered" in await as_agent(app)
        assert await app.store.channel(key) == channel


async def test_the_terminal_opens_a_new_thread_of_any_name(
    tmp_path: Path, sock_path: Path
) -> None:
    provider = FakeProvider([text_turn("hello")])
    async with web_cockpit(tmp_path, sock_path, provider) as (app, _, _frames):
        await app.dispatcher.handle(owner("cli", "cli:owner", "hi"))
        assert await app.store.channel("cli:owner") == "cli"
