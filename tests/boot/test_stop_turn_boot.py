"""The owner stops a running turn in a booted daemon: the web route and ``/stop``."""

import asyncio
import os
import sys
from collections.abc import Callable
from dataclasses import replace
from pathlib import Path
from typing import Any

import httpx
import pytest

from chief.adapters.base import OWNER, SYSTEM, Message
from chief.adapters.imessage_fifo import ThreadFifo
from chief.agent.session import INTERRUPTED_RESULT, STOPPED_SHELL
from chief.agent.stoppable import STOPPED_TEXT
from chief.boot.app import App
from chief.commands import NOTHING_TO_STOP
from chief.config import Config
from tests.boot.browser import PASSWORD, live_config, serving, wait_for
from tests.boot.test_stop_turns import answered_on_next_boot
from tests.fakes import CapturingAdapter, FakeProvider, text_turn, tool_turn

THREAD = "cli:home"
BOUND = 10

# A tool that says it started, then never returns.
SLOW_TOOL_SERVER = """
import asyncio
import sys
from pathlib import Path

from mcp.server.fastmcp import FastMCP

mcp = FastMCP("slow")


@mcp.tool()
async def hang() -> str:
    Path(sys.argv[1]).write_text("started")
    await asyncio.sleep(300)
    return "done"


mcp.run()
"""


def config(tmp_path: Path, sock_path: Path, **overrides: Any) -> Config:
    return live_config(
        tmp_path,
        sock_path,
        shell_sandbox=False,
        typesafe_screen_tools=(),
        **overrides,
    )


def say(text: str, sender: str = OWNER) -> Message:
    return Message(channel="cli", sender=sender, thread_key=THREAD, text=text)


def client_of(app: App) -> CapturingAdapter:
    client = CapturingAdapter("cli")
    app.dispatcher.register(client)
    return client


def sent(client: CapturingAdapter) -> list[str]:
    return [text for _thread, text in client.sent if not text.startswith("⚙")]


async def start(app: App, text: str, ready: Callable[[], bool]) -> "asyncio.Task[None]":
    turn = asyncio.create_task(app.dispatcher.handle(say(text)))
    await wait_for(ready)
    return turn


async def history(app: App) -> list[dict[str, Any]]:
    return await app.store.load(THREAD)


def shell_description(provider: FakeProvider) -> str:
    return next(s.description for s in provider.tool_specs[-1] if s.name == "shell")


def alive(pid: int) -> bool:
    """Whether a process runs; one ended and not yet reaped does not."""
    try:
        os.kill(pid, 0)
        return Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()[0] != "Z"
    except ProcessLookupError:
        return False
    except FileNotFoundError:  # no /proc: the signal is the whole answer
        return True


async def web_stop(app: App, base_url: str, turn: str | None = None) -> httpx.Response:
    """Press the page's Stop for the running turn, or for the ``turn`` given."""
    session = app.manager.peek(THREAD)
    turn = turn or (session.turn_id if session else None)
    async with httpx.AsyncClient(base_url=base_url) as web:
        await web.post("/login", data={"password": PASSWORD})
        return await web.post("/stop", json={"thread": THREAD, "turn": turn})


@pytest.mark.parametrize("by", ["web", "command"])
async def test_stop_ends_a_long_shell_command_and_the_chat_goes_on(
    tmp_path: Path, sock_path: Path, by: str
) -> None:
    pids = tmp_path / "pids"
    command = f"sleep 300 & echo $! >> {pids}; sh -c 'echo $$ >> {pids}; sleep 300'"
    provider = FakeProvider(
        [tool_turn("shell", {"command": command}), text_turn("next answered")]
    )
    settings = config(
        tmp_path, sock_path, gate_approved=("shell",), shell_timeout_seconds=300
    )
    async with serving(settings, provider) as (app, base_url):
        client = client_of(app)
        turn = await start(
            app, "go", lambda: pids.exists() and len(pids.read_text().split()) == 2
        )
        # Waits behind the running turn, and runs as a turn of its own after it.
        queued = asyncio.create_task(app.dispatcher.handle(say("and then")))
        async with asyncio.timeout(BOUND):
            over = await web_stop(app, base_url, "an-earlier-turn")
            assert over.status_code == 409 and not turn.done()
            if by == "web":
                assert (await web_stop(app, base_url)).status_code == 200
            else:
                await app.dispatcher.handle(say("/stop"))
            await asyncio.gather(turn, queued)

        started = [int(pid) for pid in pids.read_text().split()]
        await wait_for(lambda: not any(alive(pid) for pid in started))
        assert sent(client) == [STOPPED_TEXT, "next answered"]
        messages = await history(app)
        assert [m["role"] for m in messages] == [
            *("user", "assistant", "tool", "assistant"),
            *("user", "assistant"),
        ]
        assert INTERRUPTED_RESULT in messages[2]["content"]
        assert messages[2]["content"].endswith(STOPPED_SHELL)
        assert "background jobs" in shell_description(provider)
        assert "owner stops" in shell_description(provider)
        assert (await web_stop(app, base_url)).status_code == 409

        await app.dispatcher.handle(say("/stop"))
        assert sent(client)[-1] == NOTHING_TO_STOP


async def test_a_stopped_turn_is_not_resumed_after_a_restart(
    tmp_path: Path, sock_path: Path
) -> None:
    provider = FakeProvider([text_turn("never")])
    provider.gate = asyncio.Event()
    settings = config(tmp_path, sock_path)
    async with serving(settings, provider) as (app, _):
        client_of(app)
        turn = await start(app, "go", provider.entered.is_set)
        async with asyncio.timeout(BOUND):
            await app.dispatcher.handle(say("/stop"))
            await turn

    assert (await answered_on_next_boot(settings)).calls == []


async def test_stop_ends_an_mcp_call(tmp_path: Path, sock_path: Path) -> None:
    script, marker = tmp_path / "slow.py", tmp_path / "started"
    script.write_text(SLOW_TOOL_SERVER)
    command = [sys.executable, str(script), str(marker)]
    provider = FakeProvider([tool_turn("mcp_slow_hang", {}), text_turn("fine")])
    settings = config(
        tmp_path,
        sock_path,
        mcp_servers={"slow": {"command": command}},
        gate_approved=("mcp_slow_hang",),
    )
    async with serving(settings, provider) as (app, _):
        client = client_of(app)
        turn = await start(app, "go", marker.exists)
        async with asyncio.timeout(BOUND):
            await app.dispatcher.handle(say("/stop"))
            await turn
            await app.dispatcher.handle(say("again"))

        assert sent(client) == [STOPPED_TEXT, "fine"]
        assert (await history(app))[2]["content"].endswith(INTERRUPTED_RESULT)


async def test_stop_closes_the_card_a_turn_waits_on(
    tmp_path: Path, sock_path: Path
) -> None:
    ran = tmp_path / "ran"
    provider = FakeProvider([tool_turn("shell", {"command": f"touch {ran}"})])
    async with serving(config(tmp_path, sock_path), provider) as (app, _):
        client = client_of(app)
        frames = app.hub.listen(THREAD)
        turn = await start(app, "go", lambda: any("(#1)" in t for t in sent(client)))
        card = next(t for t in sent(client) if "(#1)" in t)
        # A reply to the card answers it, but a ``/stop`` sent so is a stop.
        assert not app.dispatcher.resolve_approval(
            replace(say("/stop"), replying_to=card)
        )
        async with asyncio.timeout(BOUND):
            await app.dispatcher.handle(say("/stop"))
            await turn

        closed = []
        while not frames.empty():
            frame = frames.get_nowait()
            if frame["type"] == "approval_resolved":
                closed.append((frame["id"], frame["verdict"]))
        assert closed == [(1, "withdrawn")]
        provider.then(text_turn("just text"))
        await app.dispatcher.handle(say("yes 1"))  # answers nothing any more
        assert not ran.exists()
        assert INTERRUPTED_RESULT in (await history(app))[2]["content"]


async def test_only_the_owner_can_stop(tmp_path: Path, sock_path: Path) -> None:
    provider = FakeProvider([text_turn("answered")])
    provider.gate = asyncio.Event()
    async with serving(config(tmp_path, sock_path), provider) as (app, _):
        client = client_of(app)
        turn = await start(app, "go", provider.entered.is_set)
        await app.dispatcher.handle(say("/stop", SYSTEM))
        assert sent(client) == ["error: only the owner can /stop a turn."]
        await app.dispatcher.handle(say("/help"))
        assert "/stop" in sent(client)[-1]
        provider.gate.set()
        await asyncio.wait_for(turn, BOUND)
        assert sent(client)[-1] == "answered"


async def test_stop_does_not_wait_in_the_imessage_queue(
    tmp_path: Path, sock_path: Path
) -> None:
    """The poll offers each row to ``try_inject`` before its thread's queue."""
    provider = FakeProvider([text_turn("queued answered")])
    provider.gate = asyncio.Event()
    async with serving(config(tmp_path, sock_path), provider) as (app, _):
        client = client_of(app)
        fifo = ThreadFifo(
            lambda message, ticket: app.dispatcher.handle(message, ticket=ticket)
        )
        fifo.put(say("go"))
        await wait_for(provider.entered.is_set)
        fifo.put(say("and then"))
        # A boot resume holding the thread does not hold a stop back either.
        app.dispatcher.hold([THREAD])
        provider.gate = None

        async with asyncio.timeout(BOUND):
            assert await app.dispatcher.try_inject(say("/stop"), fifo.put)
            await wait_for(lambda: sent(client) == [STOPPED_TEXT])
            app.dispatcher.release(THREAD)
            await fifo.drain()
        await fifo.stop()

        assert sent(client) == [STOPPED_TEXT, "queued answered"]
