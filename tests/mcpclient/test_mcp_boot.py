"""MCP through the booted daemon: production wiring, real subprocess.

These boot ``build_app`` against a real stdio MCP subprocess declared by a
real package manifest — no mock stands in for the subprocess, its
environment, or the post_tool hook. Only the LLM provider is swapped, the
one scripted fake the suite allows (PRD #183).
"""

import asyncio
import json
import logging
import sys
from pathlib import Path
from typing import Any

import pytest
import yaml

from chief.adapters.base import Message
from chief.handover import BOOT, DESKTOP_CLOSED, JOB_ENV
from chief.mcpclient.config import ServerConfig
from chief.persistence.db import init_schema, make_engine, make_session_factory
from chief.persistence.session_dirs import session_dir
from chief.persistence.session_files import SETTINGS_FILE
from chief.persistence.store import MessageStore
from chief.pkg import McpServerSpec, PackageLibrary
from tests.boot.test_app import boot, make_config, read_finals, send_frame, shutdown
from tests.fakes import (
    CapturingAdapter,
    FakeProvider,
    disk_settings,
    text_turn,
    tool_turn,
)
from tests.mcpclient.test_mcp import write_server, write_slow_server
from tests.subagents.test_subagents_async import AGENT_MD, SUB_PROMPT

HOOK_MODULE = (
    "from chief.hooks.posttool import Annotate\n"
    "\n"
    "\n"
    "def register(context, hooks):\n"
    "    @hooks.post_tool\n"
    "    async def screen(call, result):\n"
    "        return Annotate(f'screened {call.name}')\n"
    "\n"
    "    hooks.tool_list('adding', allow=('mcp_testsrv_add',))\n"
)


def install_mcp_package(
    tmp_path: Path, command: tuple[str, ...], monkeypatch: pytest.MonkeyPatch
) -> Path:
    """Write a real package declaring `command` as an MCP server plus a
    post_tool hook, mark it installed, and return the packages root.

    build_app tests are isolated from the operator's install state (see
    tests/conftest.py), so the roots are supplied explicitly: packages_dir
    through Config, the registry by re-pointing the same constant conftest
    already neutralizes.
    """
    root = tmp_path / "packages"
    pkg = root / "mcpfixture"
    pkg.mkdir(parents=True)
    (pkg / "manifest.yaml").write_text(
        yaml.safe_dump(
            {
                "name": "mcpfixture",
                "description": "fixture package with a real mcp server",
                "hooks": {"module": "hooks.py", "register": "register"},
                "mcp_servers": {"testsrv": {"command": list(command)}},
            }
        )
    )
    (pkg / "hooks.py").write_text(HOOK_MODULE)
    registry = tmp_path / "installed.yaml"
    registry.write_text("mcpfixture:\n  source: bundled\n")
    monkeypatch.setattr("chief.boot.hooks.INSTALLED_REGISTRY", registry)
    return root


async def wait_for_call(provider: FakeProvider, marker: str) -> int:
    """Index of the first recorded model call whose messages carry ``marker``."""

    async def poll() -> int:
        while True:
            for index, messages in enumerate(provider.calls):
                if marker in json.dumps(messages):
                    return index
            await asyncio.sleep(0)

    return await asyncio.wait_for(poll(), timeout=5)


def offered(provider: FakeProvider, index: int) -> set[str]:
    return {spec.name for spec in provider.tool_specs[index]}


def supervise_tasks() -> set[asyncio.Task[Any]]:
    """Live MCP supervising tasks, read off the event loop itself rather than
    the manager's own bookkeeping (same posture as tests/mcpclient/test_mcp.py)."""
    return {
        task
        for task in asyncio.all_tasks()
        if "supervise" in getattr(task.get_coro(), "__qualname__", "")
    }


async def test_boot_keeps_the_told_names_in_the_private_folder(
    tmp_path: Path, sock_path: Path
) -> None:
    for name in ("mcp-start-notified.json", "mcp-oauth-notified.json"):
        (tmp_path / name).write_text('["a"]')

    app, streams = await boot(make_config(tmp_path, sock_path), FakeProvider([]))
    await shutdown(app, streams)

    for name in ("mcp-start-notified.json", "mcp-oauth-notified.json"):
        assert json.loads((tmp_path / "state" / name).read_text()) == ["a"]


async def test_booted_app_registers_a_manifest_declared_servers_tools(
    tmp_path: Path, sock_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    command = write_server(tmp_path)
    root = install_mcp_package(tmp_path, command, monkeypatch)

    # Assert the manifest side first, so the config below is provably the
    # *same* server the package declares.
    package = PackageLibrary((root,)).get("mcpfixture")
    assert package is not None
    assert package.mcp_servers == (McpServerSpec(name="testsrv", command=command),)

    config = make_config(
        tmp_path,
        sock_path,
        packages_dir=root,
        mcp_servers={"testsrv": {"command": list(command)}},
    )
    provider = FakeProvider([text_turn("ok")])
    app, streams = await boot(config, provider)
    try:
        send_frame(streams, "hi")
        await read_finals(streams, 1)
        offered = {spec.name for spec in provider.tool_specs[0]}
        assert {
            "mcp_testsrv_add",
            "mcp_testsrv_env_var",
            "mcp_testsrv_cwd",
        } <= offered
    finally:
        await shutdown(app, streams)


async def test_a_chat_may_take_a_tool_list_a_package_registers(
    tmp_path: Path, sock_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    command = write_server(tmp_path)
    config = make_config(
        tmp_path,
        sock_path,
        packages_dir=install_mcp_package(tmp_path, command, monkeypatch),
        mcp_servers={"testsrv": {"command": list(command)}},
    )
    provider = FakeProvider([text_turn("ok")])
    app, streams = await boot(config, provider)
    try:
        await app.store.ensure_session("cli:t1", "cli")
        settings = session_dir("cli:t1") / SETTINGS_FILE
        settings.parent.mkdir(parents=True, exist_ok=True)
        settings.write_text("tools: {set: adding}\n")
        send_frame(streams, "hi")
        await read_finals(streams, 1)
        assert offered(provider, 0) == {"group_chat", "send_msg", "mcp_testsrv_add"}
    finally:
        await shutdown(app, streams)


async def test_a_chat_with_other_people_is_offered_the_exa_servers_tools_only(
    tmp_path: Path, sock_path: Path
) -> None:
    command = list(write_server(tmp_path))
    config = make_config(
        tmp_path,
        sock_path,
        imessage_owner_handles=("+15550000001",),
        mcp_servers={"exa": {"command": command}, "exa_two": {"command": command}},
    )
    provider = FakeProvider([text_turn("ok")])
    app, streams = await boot(config, provider)
    try:
        app.dispatcher.register(CapturingAdapter("imessage"))
        thread = "+15559990000"
        await app.store.ensure_session(thread, "imessage")
        await app.dispatcher.handle(
            Message(channel="imessage", sender="system", thread_key=thread, text="hi")
        )
        await wait_for_call(provider, "hi")
        names = offered(provider, 0)
        assert {"reply", "send_msg", "mcp_exa_add"} <= names
        assert not {name for name in names if name.startswith("mcp_exa_two_")}
    finally:
        await shutdown(app, streams)


async def test_with_the_desktop_closed_a_browser_call_says_what_opens_it(
    tmp_path: Path, sock_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The server isn't started: it would open windows nobody can see."""
    monkeypatch.setenv(JOB_ENV, BOOT)
    config = make_config(
        tmp_path,
        sock_path,
        mcp_servers={
            "browser": {"command": ["/bin/false"], "needs_desktop": True},
            "testsrv": {"command": list(write_server(tmp_path))},
        },
    )
    provider = FakeProvider([tool_turn("mcp_browser_navigate", {}), text_turn("ok")])
    app, streams = await boot(config, provider)
    try:
        send_frame(streams, "hi")
        await read_finals(streams, 1)
        assert "mcp_testsrv_add" in offered(provider, 0)
        assert DESKTOP_CLOSED in json.dumps(provider.calls[0])  # the prompt
        assert provider.calls[1][-1]["content"] == f"error: {DESKTOP_CLOSED}"
    finally:
        await shutdown(app, streams)


async def test_declared_env_reaches_the_child_and_post_tool_screens_the_result(
    tmp_path: Path, sock_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    command = write_server(tmp_path)
    root = install_mcp_package(tmp_path, command, monkeypatch)
    # An MCP tool is not read_only, so the gate needs it pre-approved or it
    # raises an approval card and the scripted turns desync.
    config = make_config(
        tmp_path,
        sock_path,
        packages_dir=root,
        mcp_servers={
            "testsrv": {
                "command": list(command),
                "env": {"MCP_TEST_SECRET": "s3cr3t"},
            },
        },
        gate_approved=("mcp_testsrv_env_var",),
    )
    provider = FakeProvider(
        [
            tool_turn("mcp_testsrv_env_var", {"name": "MCP_TEST_SECRET"}),
            # No TypeSafe key in tests: the core injection screen falls back
            # to a classifier turn on the same provider, and passes it.
            text_turn("CLEAN"),
            text_turn("done"),
        ]
    )
    app, streams = await boot(config, provider)
    try:
        send_frame(streams, "hi")
        await read_finals(streams, 1)
        assert provider.calls[1][-1]["content"] == "s3cr3t", "screened first"
        # One equality, two proofs: `s3cr3t` came back from os.environ inside
        # the real child process (so the configured env reached it), and the
        # fixture package's registered post_tool hook annotated the payload
        # before the model ever saw it.
        assert provider.calls[2][-1]["content"] == (
            '<hook source="mcpfixture">\nscreened mcp_testsrv_env_var\n</hook>'
            "\n\ns3cr3t"
        )
    finally:
        await shutdown(app, streams)


async def test_a_server_that_fails_to_start_costs_only_its_tools(
    tmp_path: Path, sock_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    empty = tmp_path / "empty"
    empty.mkdir()
    config = make_config(
        tmp_path,
        sock_path,
        packages_dir=empty,
        mcp_servers={
            # A real command that exits immediately: connect fails fast, with
            # no timeout wait.
            "dead": {"command": [sys.executable, str(tmp_path / "missing.py")]},
            "testsrv": {"command": list(write_server(tmp_path))},
        },
    )
    provider = FakeProvider([text_turn("still here")])
    with caplog.at_level(logging.ERROR):
        app, streams = await boot(config, provider)
    try:
        assert "mcp server dead" in caplog.text
        send_frame(streams, "hi")
        final = (await read_finals(streams, 1))[0]
        assert final["text"] == "still here"
        offered = {spec.name for spec in provider.tool_specs[0]}
        assert "mcp_testsrv_add" in offered
        assert not any(name.startswith("mcp_dead_") for name in offered)
    finally:
        await shutdown(app, streams)


async def test_a_timed_out_connect_leaks_no_task_and_keeps_the_daemon_up(
    tmp_path: Path, sock_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    empty = tmp_path / "empty"
    empty.mkdir()
    config = make_config(
        tmp_path,
        sock_path,
        packages_dir=empty,
        mcp_servers={
            "slowsrv": {
                "command": list(write_slow_server(tmp_path)),
                "timeout": 0.3,
            },
            "testsrv": {"command": list(write_server(tmp_path))},
        },
    )
    provider = FakeProvider([text_turn("still here")])
    with caplog.at_level(logging.ERROR):
        app, streams = await boot(config, provider)
    try:
        assert "slowsrv" in caplog.text
        # One, not zero: a healthy server's supervising task holds its
        # transport open by design. A leaked slowsrv supervisor — which
        # McpManager.stop could no longer cancel — would make it 2.
        assert len(supervise_tasks()) == 1
        send_frame(streams, "hi")
        final = (await read_finals(streams, 1))[0]
        assert final["text"] == "still here"
        offered = {spec.name for spec in provider.tool_specs[0]}
        assert "mcp_testsrv_add" in offered
        assert not any(name.startswith("mcp_slowsrv_") for name in offered)
    finally:
        await shutdown(app, streams)


async def test_an_opt_in_servers_tools_reach_only_a_session_that_enables_them(
    tmp_path: Path, sock_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`opt_in: true` hides a server's tools from every session until that
    session lists them with `session action=mcp`; other threads never see
    them."""
    command = write_server(tmp_path)
    root = install_mcp_package(tmp_path, command, monkeypatch)
    config = make_config(
        tmp_path,
        sock_path,
        packages_dir=root,
        mcp_servers={"testsrv": {"command": list(command), "opt_in": True}},
        gate_approved=("session",),
    )
    provider = FakeProvider(
        [
            tool_turn("session", {"action": "mcp", "mcp": ["mcp_testsrv_add"]}),
            text_turn("enabled"),
            text_turn("t2 reply"),
            text_turn("t1 again"),
        ]
    )
    app, streams = await boot(config, provider)
    try:
        send_frame(streams, "hi")
        card = (await read_finals(streams, 1))[0]
        assert "approve showing MCP tools" in card["text"]
        send_frame(streams, "yes 1")
        await read_finals(streams, 1)
        send_frame(streams, "hi", thread="t2")
        await read_finals(streams, 1)
        send_frame(streams, "again")
        await read_finals(streams, 1)
        assert disk_settings("cli:t1") == {"mcp": {"shown": ["mcp_testsrv_add"]}}
        offered = [{s.name for s in specs} for specs in provider.tool_specs]
        assert not any(n.startswith("mcp_testsrv_") for n in offered[0])
        assert "mcp_testsrv_add" in offered[1]  # t1, right after enabling
        assert "mcp_testsrv_env_var" not in offered[1]  # only what it listed
        assert not any(n.startswith("mcp_testsrv_") for n in offered[2])  # t2
        assert "mcp_testsrv_add" in offered[3]  # t1 keeps it
    finally:
        await shutdown(app, streams)


async def test_a_hidden_plain_servers_tools_vanish_after_an_approved_card(
    tmp_path: Path, sock_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`session action=mcp_hide` raises its own card even with `session`
    always-approved; once approved, that thread stops seeing the tools while
    other threads keep them."""
    command = write_server(tmp_path)
    root = install_mcp_package(tmp_path, command, monkeypatch)
    config = make_config(
        tmp_path,
        sock_path,
        packages_dir=root,
        mcp_servers={"testsrv": {"command": list(command)}},
        gate_approved=("session",),
    )
    hide = {"action": "mcp_hide", "mcp": ["mcp_testsrv_*"]}
    provider = FakeProvider(
        [
            tool_turn("session", hide),
            text_turn("hidden"),
            text_turn("t2 reply"),
        ]
    )
    app, streams = await boot(config, provider)
    try:
        send_frame(streams, "hide exa")
        card = (await read_finals(streams, 1))[0]
        assert "approve hiding MCP tools" in card["text"]
        send_frame(streams, "yes 1")
        assert (await read_finals(streams, 1))[0]["text"] == "hidden"
        send_frame(streams, "hi", thread="t2")
        await read_finals(streams, 1)
        offered = [{s.name for s in specs} for specs in provider.tool_specs]
        assert "mcp_testsrv_add" in offered[0]  # before the hide
        assert not any(n.startswith("mcp_testsrv_") for n in offered[1])
        assert "mcp_testsrv_add" in offered[2]  # t2 is unaffected
        assert disk_settings("cli:t1") == {"mcp": {"hidden": ["mcp_testsrv_*"]}}
    finally:
        await shutdown(app, streams)


async def test_a_subagent_sees_its_parents_opt_ins_from_settings_yaml(
    tmp_path: Path, sock_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A hand-written `mcp.shown` is read when the thread's session is created.
    Its subagent is built with the parent's thread key, so it inherits the
    opt-in; a thread that never listed the server does not see its tools."""
    command = write_server(tmp_path)
    root = install_mcp_package(tmp_path, command, monkeypatch)
    agents = tmp_path / "agents"
    agents.mkdir()
    (agents / "researcher.md").write_text(AGENT_MD)
    path = session_dir("cli:t1")
    path.mkdir(parents=True)
    (path / SETTINGS_FILE).write_text("mcp:\n  shown: [mcp_testsrv_add]\n")
    config = make_config(
        tmp_path,
        sock_path,
        packages_dir=root,
        # opt_in: without it every thread sees the tools, and the test proves nothing.
        mcp_servers={"testsrv": {"command": list(command), "opt_in": True}},
        agents_dir=agents,
        typesafe_screen_tools=("shell",),
        gate_approved=("spawn_agent",),
    )
    # Boot sweeps session directories with no row, so the thread needs one.
    engine = make_engine(tmp_path / "chief.db")
    await init_schema(engine)
    await MessageStore(make_session_factory(engine)).ensure_session("cli:t1", "cli")
    await engine.dispose()
    # Parked after its first call is recorded: it never finishes, so the parent
    # never gets a completion notice it has no script for.
    hold = asyncio.Event()
    provider = FakeProvider([])
    provider.route(SUB_PROMPT, [text_turn("done")], hold=hold)
    provider.route(
        "SPAWN-IT",
        [
            tool_turn("spawn_agent", {"name": "researcher", "task": "x"}),
            text_turn("spawned"),
        ],
    )
    provider.route("T2-HI", [text_turn("t2 reply")])
    app, streams = await boot(config, provider)
    try:
        send_frame(streams, "SPAWN-IT")
        await read_finals(streams, 1)
        parent = await wait_for_call(provider, "SPAWN-IT")
        assert "mcp_testsrv_add" in offered(provider, parent)
        subagent = await wait_for_call(provider, SUB_PROMPT)
        assert "mcp_testsrv_add" in offered(provider, subagent)
        send_frame(streams, "T2-HI", thread="t2")
        await read_finals(streams, 1)
        other = await wait_for_call(provider, "T2-HI")
        assert not any(n.startswith("mcp_testsrv_") for n in offered(provider, other))
    finally:
        await shutdown(app, streams)


async def test_a_server_swapped_in_and_out_reaches_the_next_model_call(
    tmp_path: Path, sock_path: Path
) -> None:
    command = write_server(tmp_path)
    calls = [tool_turn("mcp_late_add", {"a": 1, "b": 2}), text_turn("3")]
    gone = [tool_turn("mcp_late_add", {"a": 1, "b": 2}), text_turn("gone")]
    provider = FakeProvider([text_turn("none yet"), *calls, *gone])
    config = make_config(
        tmp_path, sock_path, gate_approved=("*",), typesafe_screen_tools=("shell",)
    )
    app, streams = await boot(config, provider)
    manager = app.mcp_manager
    try:
        send_frame(streams, "one")
        await read_finals(streams, 1)
        assert "mcp_late_add" not in offered(provider, 0)

        late = ServerConfig(name="late", command=command)
        manager.swap([await manager.prepare(late)], [])
        send_frame(streams, "two")
        await read_finals(streams, 1)
        assert "mcp_late_add" in offered(provider, 1)
        assert "3" in json.dumps(provider.calls[2][-1])

        manager.swap([], ["late"])
        send_frame(streams, "three")
        await read_finals(streams, 1)
        assert "mcp_late_add" not in offered(provider, 3)
        assert "'late' was removed" in json.dumps(provider.calls[4][-1])
    finally:
        await shutdown(app, streams)


async def test_an_opt_in_server_swapped_in_is_off_until_a_group_names_it(
    tmp_path: Path, sock_path: Path
) -> None:
    config = make_config(tmp_path, sock_path)
    app, streams = await boot(config, FakeProvider([]))
    try:
        sets = app.dispatcher._manager.tool_sets
        late = ServerConfig(name="late", command=write_server(tmp_path), opt_in=True)
        app.mcp_manager.swap([await app.mcp_manager.prepare(late)], [])
        assert sets.is_opt_in("mcp_late_add")
        assert not sets.names_tool("web:a", "mcp_late_add", other_people=False)
        assert "mcp_late_add" in app.dispatcher._manager.mcp.opt_in
        app.mcp_manager.swap([], ["late"])
        assert not app.dispatcher._manager.mcp.opt_in
    finally:
        await shutdown(app, streams)
