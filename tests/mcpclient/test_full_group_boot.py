"""``full`` without a server's tools, in the booted daemon with a real MCP server.

One chat has a group for them besides. No other chat gets them, however it is made,
and a tool the server adds later reaches only that chat.
"""

from pathlib import Path
from typing import Any

from chief.boot.app import App
from chief.config import load_config
from chief.persistence.session_files import SessionFiles
from chief.provider.base import ToolCall
from tests.boot.test_app import boot, make_config, shutdown
from tests.fakes import CapturingAdapter, FakeProvider, text_turn
from tests.mcpclient.test_mcp import write_server
from tests.subagents.test_subagents_async import AGENT_MD, SPAWN_PASSES

CONFIG = """\
tool_profiles:
  full:
    allow: ["*", mcp_testsrv_cwd]
    deny: ["server:testsrv"]
    permissions: {chats: all}
  trading: {allow: ["server:testsrv"]}
"""
ADD, CWD, LATE = "mcp_testsrv_add", "mcp_testsrv_cwd", "mcp_testsrv_late"
LATER = '\n\n@mcp.tool()\ndef late() -> str:\n    return "late"\n\n\nmcp.run('


async def test_what_full_leaves_out_reaches_only_the_chat_given_it_besides(
    tmp_path: Path, sock_path: Path
) -> None:
    command = list(write_server(tmp_path))
    (tmp_path / "config.yaml").write_text(CONFIG)
    agents = tmp_path / "agents"
    agents.mkdir()
    (agents / "researcher.md").write_text(AGENT_MD)
    config = make_config(
        tmp_path,
        sock_path,
        tool_profiles=load_config(tmp_path / "config.yaml").tool_profiles,
        mcp_servers={"testsrv": {"command": command}},
        agents_dir=agents,
        gate_approved=("spawn_agent",),
        **SPAWN_PASSES,
    )

    async def tools(app: App, thread: str, subagent: str | None = None) -> Any:
        app.dispatcher.register(CapturingAdapter("web"))
        await app.dispatcher._manager.get_or_create(thread, "web")
        make: Any = app.dispatcher._manager._tools_factory
        return make(thread, "web", subagent)

    async def offered(app: App, thread: str) -> set[str]:
        names = {spec.name for spec in (await tools(app, thread)).specs()}
        assert "shell" in names
        return names & {ADD, CWD, LATE}

    app, streams = await boot(config, FakeProvider([text_turn("ok")] * 9))
    try:
        assert await offered(app, "web:plain") == {CWD}
        await app.store.ensure_session("web:trader", "web")
        SessionFiles().set_tools_list("web:trader", ["full", "trading"])
        assert await offered(app, "web:trader") == {ADD, CWD}

        make = {"action": "create", "thread_key": "web:made", "channel": "web"}
        said = await (await tools(app, "web:trader")).dispatch(
            ToolCall("1", "session", make)
        )
        assert "on the group full alone, without trading" in said
        assert await offered(app, "web:made") == {CWD}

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
            assert await offered(app, thread) == {CWD}
        assert await offered(app, "web:trader") == {ADD, CWD, LATE}
    finally:
        await shutdown(app, streams)
