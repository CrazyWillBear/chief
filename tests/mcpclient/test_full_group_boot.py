"""A server's tools that ``full`` doesn't give, in the daemon with a real MCP server.

One chat has a group for them besides. No other chat gets them, however it is made,
and a tool the server adds later reaches only that chat.
"""

from pathlib import Path
from typing import Any

import pytest

from chief.adapters.base import Message
from chief.boot.app import App
from chief.config import load_config
from chief.persistence.session_files import SessionFiles, ToolPlace
from chief.provider.base import ToolCall
from tests.boot.test_app import boot, make_config, shutdown
from tests.fakes import CapturingAdapter, FakeProvider, text_turn
from tests.mcpclient.test_mcp import write_server
from tests.subagents.test_subagents_async import AGENT_MD, SPAWN_PASSES, until

LEFT_OUT = """\
tool_profiles:
  full:
    allow: ["*", mcp_testsrv_cwd]
    deny: ["server:testsrv"]
    permissions: {chats: all}
  trading: {allow: ["server:testsrv"]}
"""
OPT_IN = """\
tool_profiles:
  trading: {allow: ["server:testsrv"]}
"""
ADD, CWD, LATE = "mcp_testsrv_add", "mcp_testsrv_cwd", "mcp_testsrv_late"
LATER = '\n\n@mcp.tool()\ndef late() -> str:\n    return "late"\n\n\nmcp.run('


async def tools(app: App, thread: str, subagent: str | None = None) -> Any:
    app.dispatcher.register(CapturingAdapter("web"))
    await app.dispatcher._manager.get_or_create(thread, "web")
    make: Any = app.dispatcher._manager._tools_factory
    return make(thread, "web", subagent)


async def offered(app: App, thread: str) -> set[str]:
    names = {spec.name for spec in (await tools(app, thread)).specs()}
    assert "shell" in names
    return names & {ADD, CWD, LATE}


@pytest.mark.parametrize(
    ("text", "opt_in", "rest"),
    [
        (LEFT_OUT, False, {CWD}),
        # The server is off by default instead, and full's "*" doesn't put it on.
        (OPT_IN, True, set()),
    ],
    ids=["left-out", "opt-in"],
)
async def test_what_full_does_not_give_reaches_only_the_chat_given_it_besides(
    tmp_path: Path, sock_path: Path, text: str, opt_in: bool, rest: set[str]
) -> None:
    command = list(write_server(tmp_path))
    (tmp_path / "config.yaml").write_text(text)
    agents = tmp_path / "agents"
    agents.mkdir()
    (agents / "researcher.md").write_text(AGENT_MD)
    config = make_config(
        tmp_path,
        sock_path,
        tool_profiles=load_config(tmp_path / "config.yaml").tool_profiles,
        mcp_servers={"testsrv": {"command": command, "opt_in": opt_in}},
        agents_dir=agents,
        gate_approved=("spawn_agent",),
        **SPAWN_PASSES,
    )

    provider = FakeProvider([text_turn("ok")] * 9)
    app, streams = await boot(config, provider)
    try:
        assert await offered(app, "web:plain") == rest
        await app.store.ensure_session("web:trader", "web")
        SessionFiles().set_tools_list("web:trader", ["full", "trading"])
        assert await offered(app, "web:trader") == {ADD, CWD}
        # What runs in the chat follows it: a wake (as a schedule's or a monitor's),
        # and a subagent. A subagent of another chat has none.
        await app.dispatcher.handle(
            Message(channel="web", sender="system", thread_key="web:trader", text="go")
        )
        await until(lambda: provider.tool_specs)
        assert ADD in {spec.name for spec in provider.tool_specs[-1]}
        for thread, has in (("web:trader", True), ("web:plain", False)):
            run = await tools(app, thread, "run-1")
            assert (ADD in {spec.name for spec in run.specs()}) is has

        make = {"action": "create", "thread_key": "web:made", "channel": "web"}
        said = await (await tools(app, "web:trader")).dispatch(
            ToolCall("1", "session", make)
        )
        assert "on the group full alone, without trading" in said
        assert await offered(app, "web:made") == rest

        spawn = {"name": "researcher", "task": "y", "permission_groups": ["trading"]}
        refused = await (await tools(app, "web:plain")).dispatch(
            ToolCall("2", "spawn_agent", spawn)
        )
        assert "can't pass on permission group 'trading'" in refused
    finally:
        await shutdown(app, streams)

    script = tmp_path / "server.py"
    script.write_text(script.read_text().replace("\n\nmcp.run(", LATER))
    app, streams = await boot(config, FakeProvider([text_turn("ok")] * 9))
    try:
        for thread in ("web:plain", "web:made"):
            assert await offered(app, thread) == rest
        assert await offered(app, "web:trader") == {ADD, CWD, LATE}
    finally:
        await shutdown(app, streams)


async def test_a_service_the_owner_switched_off_stays_off_for_what_it_adds_later(
    tmp_path: Path, sock_path: Path
) -> None:
    command = list(write_server(tmp_path))
    servers = {"testsrv": {"command": command}}
    config = make_config(tmp_path, sock_path, mcp_servers=servers)
    off: dict[str, list[ToolPlace]] = {"server:testsrv": ["off"]}
    app, streams = await boot(config, FakeProvider([]))
    try:
        for thread in ("web:shut", "web:one", "web:plain"):
            await app.store.ensure_session(thread, "web")
            assert await offered(app, thread) == {ADD, CWD}
        files = SessionFiles()
        files.set_tools("web:shut", off)
        files.set_tools("web:one", {**off, ADD: ["on"]})
        assert await offered(app, "web:shut") == set()
        assert await offered(app, "web:one") == {ADD}  # by its own name

        # A chat it makes has the switch too, and it can't give a tool back there.
        shut = await tools(app, "web:shut")
        make = {"action": "create", "thread_key": "web:made", "channel": "web"}
        assert "registered" in await shut.dispatch(ToolCall("1", "session", make))
        give = {"action": "tools", "thread_key": "web:made"}
        for name in (ADD, "server:testsrv"):
            call = ToolCall("2", "session", {**give, "give_back": [name]})
            assert "gave back" not in await shut.dispatch(call)
    finally:
        await shutdown(app, streams)

    script = tmp_path / "server.py"
    script.write_text(script.read_text().replace("\n\nmcp.run(", LATER))
    app, streams = await boot(config, FakeProvider([]))
    try:
        assert await offered(app, "web:plain") == {ADD, CWD, LATE}
        assert await offered(app, "web:one") == {ADD}
        for thread in ("web:shut", "web:made"):
            assert await offered(app, thread) == set()
    finally:
        await shutdown(app, streams)
