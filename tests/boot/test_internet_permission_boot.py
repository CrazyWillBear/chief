"""The booted daemon gives, asks for or refuses the internet by a chat's permissions."""

import asyncio
import shutil
from pathlib import Path
from typing import Any

import pytest

from chief.boot.app import build_app
from chief.config.schema import ToolProfile
from chief.gate_text import NO_INTERNET, WAITING
from chief.permissions import Permissions
from chief.persistence.session_dirs import session_dir
from chief.persistence.session_files import SETTINGS_FILE
from chief.persistence.store import MessageStore
from chief.provider.base import ToolCall
from chief.tools.shell.sandbox import Sandbox
from tests.boot.test_app import make_config
from tests.fakes import FakeProvider
from tests.tools.test_shell_sandbox import require_sandbox

PERSON = "+15550000009"


async def serve(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
    await reader.readuntil(b"\r\n\r\n")
    writer.write(b"HTTP/1.0 200 OK\r\n\r\nreached")
    await writer.drain()
    writer.close()


def outcome(said: str) -> str:
    """What became of a command, less the number of its card."""
    return said.partition(WAITING)[1] or said


@pytest.mark.skipif(shutil.which("curl") is None, reason="needs curl")
async def test_a_change_counts_at_the_next_command(
    tmp_path: Path, sock_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    online = ToolProfile(allow=("shell",), permissions=Permissions(internet="yes"))
    config = make_config(tmp_path, sock_path, tool_profiles={"online": online})
    app = await build_app(config, provider=FakeProvider([]))
    problem = None if app.shell_service.offline else "the shell has no walls"
    require_sandbox(Sandbox((), problem))
    server = await asyncio.start_server(serve, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    command = f"curl -sS http://127.0.0.1:{port}"

    async def ran(thread: str, channel: str, settings: str) -> str:
        path = session_dir(thread) / SETTINGS_FILE
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(settings)
        manager = app.dispatcher._manager
        session = await manager.get_or_create(thread, channel)
        call = ToolCall(id="1", name="shell", arguments={"command": command})
        said = str(await session._tools.dispatch(call))
        # A subagent may what its chat may, and no more.
        make: Any = manager._tools_factory  # its type leaves the subagent's id out
        subagent = make(thread, channel, "run-1")
        assert outcome(str(await subagent.dispatch(call))) == outcome(said)
        return said

    try:
        store: MessageStore = app.store
        await store.ensure_session(PERSON, "imessage")
        await store.ensure_session("web:a", "web")
        for chat in (("web:a", "web"), (PERSON, "imessage")):
            assert "reached" == await ran(*chat, "tools: {set: online}\n")
            taken = "tools: {set: online}\npermissions: {internet: no}\n"
            assert NO_INTERNET in await ran(*chat, taken)
            bad = "tools: {set: online}\npermissions: {internet: often}\n"
            assert NO_INTERNET in await ran(*chat, bad)
            asks = "tools: {set: online}\npermissions: {internet: ask}\n"
            assert WAITING in await ran(*chat, asks)
            given = "tools: {set: developer}\npermissions: {internet: yes}\n"
            assert "reached" == await ran(*chat, given)
    finally:
        server.close()
        await app.stop()


async def test_without_walls_the_permission_does_nothing(
    tmp_path: Path, sock_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The commands reach the network anyway, so neither value may say otherwise."""
    monkeypatch.chdir(tmp_path)
    config = make_config(
        tmp_path, sock_path, shell_sandbox=False, gate_approved=("shell",)
    )
    app = await build_app(config, provider=FakeProvider([]))
    try:
        for number, value in enumerate(("no", "yes")):
            thread = f"web:{number}"
            await app.store.ensure_session(thread, "web")
            path = session_dir(thread) / SETTINGS_FILE
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(f"permissions: {{internet: {value}}}\n")
            session = await app.dispatcher._manager.get_or_create(thread, "web")
            arguments = {"command": "curl -V"}
            call = ToolCall(id="1", name="shell", arguments=arguments)
            assert WAITING in await session._tools.dispatch(call)
    finally:
        await app.stop()
