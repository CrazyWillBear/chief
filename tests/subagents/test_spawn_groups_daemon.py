"""A subagent's tools follow what changes while it runs: its chat, and its groups.

Either may take tools away at any call, and a subagent never gains a tool it did not
have at its start. Most tests hold the subagent's first call, make a change, then let
the subagent make its next call. The groups are changed as the Settings page does it.
"""

import asyncio
import json
import shutil
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any

import httpx
import pytest

from chief.boot.app import App
from chief.config import ToolProfile, load_config
from chief.gate_text import NO_INTERNET
from chief.permissions import ChatScope, Internet, Permissions
from chief.persistence.session_files import SessionFiles
from chief.subagents import SUBAGENT_NEVER
from chief.tools.shell.sandbox import Sandbox
from tests.boot.test_internet_permission_boot import serve
from tests.boot.test_owner_audience import wake
from tests.fakes import FakeProvider, Turn, text_turn, tool_turn
from tests.peers.test_peers import STRANGER, owner
from tests.subagents.test_subagents_async import (
    SPAWN_PASSES,
    SUB_PROMPT,
    daemon,
    spawn,
    sub_calls,
    tool_results,
    until,
)
from tests.tools.test_shell_sandbox import require_sandbox
from tests.web.test_web import login

PARENT = "cli:a"
SPAWN = "SPAWN-GROUPS"


def offered_to_sub(provider: FakeProvider) -> list[set[str]]:
    """The tool names offered on each of the subagent's calls, in order."""
    return [
        {spec.name for spec in specs}
        for call, specs in zip(provider.calls, provider.tool_specs, strict=True)
        if SUB_PROMPT in json.dumps(call)
    ]


def routes(
    provider: FakeProvider,
    sub_script: Sequence[Turn],
    go: asyncio.Event | None,
    **spawned: Any,
) -> None:
    provider.route(SUB_PROMPT, sub_script, hold=go)
    provider.route("from subagent", [text_turn("noted")])
    provider.route(SPAWN, [spawn(**spawned), text_turn("spawned")])


async def change_group(
    app: App, action: str, was: str, changes: dict[str, Any]
) -> None:
    """Save or delete a group as the Settings page does, agreeing to what it asks."""
    assert app.web_server is not None
    transport = httpx.ASGITransport(app=app.web_server.app)
    async with httpx.AsyncClient(transport=transport, base_url="http://web") as web:
        await login(web)
        groups = (await web.get("/permission-groups")).json()["groups"]
        shown = next(group for group in groups if group["name"] == was)
        body = {**shown, "was": was, "before": shown, **changes, "agreed": ""}
        asked = await web.post(f"/permission-groups/{action}", json=body)
        assert asked.status_code == 200, asked.text
        if asked.text:
            body["agreed"] = asked.text
            done = await web.post(f"/permission-groups/{action}", json=body)
            assert (done.status_code, done.text) == (200, "")


HELPERS = """\
tool_profiles:
  helpers: {allow: [read_file, load_skill, spawn_agent]}
"""


@pytest.mark.parametrize("parent", [PARENT, STRANGER])
@pytest.mark.parametrize("by", ["spawn", "file"])
@pytest.mark.parametrize(
    ("action", "changes", "left"),
    [
        # shell and, in a chat with other people, send_msg are what it never had.
        (
            "save",
            {"allow": ["load_skill", "shell", "send_msg", "spawn_agent"]},
            {"load_skill"},
        ),
        ("save", {"deny": ["read_*"]}, {"load_skill"}),
        ("save", {"name": "aides"}, {"read_file", "load_skill"}),
        ("delete", {"replacement": "developer"}, set()),
    ],
    ids=["changed", "denied", "renamed", "deleted"],
)
async def test_a_group_changed_on_the_page_only_takes_tools_from_a_running_subagent(
    tmp_path: Path,
    sock_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    parent: str,
    by: str,
    action: str,
    changes: dict[str, Any],
    left: set[str],
) -> None:
    monkeypatch.chdir(tmp_path)
    (tmp_path / "config.yaml").write_text(HELPERS)
    profiles = load_config(tmp_path / "config.yaml").tool_profiles
    go = asyncio.Event()
    provider = FakeProvider([])
    script = [tool_turn("read_file", {"path": "x.txt"}), text_turn("done")]
    named = {"permission_groups": ["helpers"]} if by == "spawn" else {}
    routes(provider, script, go, **named)
    async with daemon(
        tmp_path,
        sock_path,
        provider,
        tool_profiles=profiles,
        web_password="hunter2",
        web_port=0,
        **SPAWN_PASSES,
    ) as (app, _, _):
        if by == "file":
            file = tmp_path / "agents/researcher.md"
            file.write_text(file.read_text().replace("[full]", "[helpers]"))
        if parent == STRANGER:
            SessionFiles().set_tools_list(STRANGER, ["helpers"])
            await app.dispatcher.handle(wake(STRANGER, SPAWN))
        else:
            await app.dispatcher.handle(owner("cli", parent, SPAWN))
        await until(lambda: len(sub_calls(provider)) == 1)
        await change_group(app, action, "helpers", changes)
        go.set()
        await until(lambda: len(sub_calls(provider)) == 2)
    # An owner's chat always has send_msg; this group gives the other one none.
    always = {"finish"} if parent == STRANGER else {"finish", "send_msg"}
    before, after = offered_to_sub(provider)
    assert before == {"read_file", "load_skill"} | always
    assert after == left | always
    [result] = tool_results(sub_calls(provider)[1])
    assert result.startswith("error: tool 'read_file' ") == ("read_file" not in left)


def same_as_chat(tmp_path: Path) -> None:
    file = tmp_path / "agents/researcher.md"
    file.write_text(file.read_text().replace("permission_groups: [full]\n", ""))


@pytest.mark.parametrize("group", ["full", "helpers"])
async def test_an_agent_that_names_nothing_gets_exactly_its_chats_tools(
    tmp_path: Path, sock_path: Path, monkeypatch: pytest.MonkeyPatch, group: str
) -> None:
    monkeypatch.chdir(tmp_path)
    provider = FakeProvider([])
    routes(provider, [text_turn("done")], None)
    helpers = ToolProfile(allow=("read_file", "load_skill", "spawn_agent"))
    async with daemon(
        tmp_path,
        sock_path,
        provider,
        tool_profiles={"helpers": helpers},
        **SPAWN_PASSES,
    ) as (app, _, _):
        same_as_chat(tmp_path)
        SessionFiles().set_tools_list(PARENT, [group])
        await app.dispatcher.handle(owner("cli", PARENT, SPAWN))
        await until(lambda: len(sub_calls(provider)) == 1)
    chat = {spec.name for spec in provider.tool_specs[0]}
    [sub] = offered_to_sub(provider)
    assert sub == chat - SUBAGENT_NEVER | {"finish"}
    assert ("shell" in sub) == (group == "full")


@pytest.mark.parametrize("file", ["helpers", "same as chat"])
async def test_a_subagent_has_no_tool_its_chat_with_other_people_lost(
    tmp_path: Path, sock_path: Path, monkeypatch: pytest.MonkeyPatch, file: str
) -> None:
    monkeypatch.chdir(tmp_path)
    go = asyncio.Event()
    provider = FakeProvider([])
    script = [tool_turn("read_file", {"path": "x.txt"}), text_turn("done")]
    routes(provider, script, go)  # either way: all its chat has
    lists = {
        "helpers": ToolProfile(allow=("read_file", "load_skill", "spawn_agent")),
        "fewer": ToolProfile(allow=("load_skill", "shell", "spawn_agent")),
    }
    async with daemon(
        tmp_path, sock_path, provider, tool_profiles=lists, **SPAWN_PASSES
    ) as (app, _, _):
        if file == "same as chat":
            same_as_chat(tmp_path)
        else:  # no more than its chat has at the spawn, so no card
            agent = tmp_path / "agents/researcher.md"
            agent.write_text(agent.read_text().replace("[full]", "[helpers]"))
        files = SessionFiles()
        await app.store.ensure_session(STRANGER, "imessage")
        files.set_tools_list(STRANGER, ["helpers"])
        await app.dispatcher.handle(wake(STRANGER, SPAWN))
        await until(lambda: len(sub_calls(provider)) == 1)
        files.set_tools_list(STRANGER, ["fewer"])
        go.set()
        await until(lambda: len(sub_calls(provider)) == 2)
    before, after = offered_to_sub(provider)
    assert before == {"read_file", "load_skill", "finish"}
    assert after == {"load_skill", "finish"}


@pytest.mark.parametrize("chats", ["own", "all"])
async def test_a_subagent_reads_the_chats_its_own_chat_may_whatever_its_group_says(
    tmp_path: Path, sock_path: Path, monkeypatch: pytest.MonkeyPatch, chats: ChatScope
) -> None:
    monkeypatch.chdir(tmp_path)
    log = tmp_path / "audit.jsonl"  # quotes every chat
    log.write_text('"said elsewhere"\n')
    # The group says the opposite of the chat.
    says = Permissions(chats="all" if chats == "own" else "own")
    group = {"reader": ToolProfile(allow=("read_file",), permissions=says)}
    provider = FakeProvider([])
    script = [tool_turn("read_file", {"path": str(log)}), text_turn("done")]
    routes(provider, script, None, permission_groups=["reader"])
    async with daemon(
        tmp_path, sock_path, provider, tool_profiles=group, **SPAWN_PASSES
    ) as (app, _, _):
        SessionFiles().set_permission(PARENT, "chats", chats)
        await app.dispatcher.handle(owner("cli", PARENT, SPAWN))
        await until(lambda: len(sub_calls(provider)) == 2)
    [result] = tool_results(sub_calls(provider)[1])
    assert ("said elsewhere" in result) == (chats == "all")
    assert ("you may not read it" in result) == (chats == "own")


@pytest.mark.skipif(shutil.which("curl") is None, reason="needs curl")
@pytest.mark.parametrize("internet", ["no", "yes"])
async def test_a_subagents_terminal_follows_its_chats_internet_whatever_its_group_says(
    tmp_path: Path,
    sock_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    internet: Internet,
) -> None:
    monkeypatch.chdir(tmp_path)
    # The group says the opposite of the chat.
    says = Permissions(internet="yes" if internet == "no" else "no")
    group = {"runner": ToolProfile(allow=("shell",), permissions=says)}
    server = await asyncio.start_server(serve, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    provider = FakeProvider([])
    command = {"command": f"curl -sS http://127.0.0.1:{port}"}
    script = [tool_turn("shell", command), text_turn("done")]
    routes(provider, script, None, permission_groups=["runner"])
    async with (
        server,
        daemon(
            tmp_path,
            sock_path,
            provider,
            tool_profiles=group,
            typesafe_screen_tools=(),
        ) as (app, _, _),
    ):
        problem = None if app.shell_service.offline else "the shell has no walls"
        require_sandbox(Sandbox((), problem))
        SessionFiles().set_permission(PARENT, "internet", internet)
        await app.dispatcher.handle(owner("cli", PARENT, SPAWN))
        await until(lambda: len(sub_calls(provider)) == 2)
    [result] = tool_results(sub_calls(provider)[1])
    assert ("reached" in result) == (internet == "yes")
    assert (NO_INTERNET in result) == (internet == "no")


@pytest.mark.parametrize(
    ("change", "gone"),
    [
        pytest.param(
            lambda files: files.set_tools_list(PARENT, ["file-ops"]),
            "shell",
            id="set-narrows",
        ),
        pytest.param(
            lambda files: files.set_tools_off(PARENT, {"read_file": "owner"}),
            "read_file",
            id="off-removes",
        ),
    ],
)
async def test_a_chat_that_takes_tools_away_takes_them_from_its_subagent(
    tmp_path: Path,
    sock_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    change: Callable[[SessionFiles], None],
    gone: str,
) -> None:
    monkeypatch.chdir(tmp_path)
    go = asyncio.Event()
    provider = FakeProvider([])
    routes(
        provider,
        [tool_turn("read_file", {"path": "notes.txt"}), text_turn("done")],
        go,
    )
    async with daemon(tmp_path, sock_path, provider, **SPAWN_PASSES) as (app, _, _):
        await app.dispatcher.handle(owner("cli", PARENT, SPAWN))
        await until(lambda: len(sub_calls(provider)) == 1)
        change(SessionFiles())
        go.set()
        await until(lambda: len(sub_calls(provider)) == 2)
    before, after = offered_to_sub(provider)
    assert gone in before
    assert gone not in after


async def test_a_tool_its_chat_lacked_at_spawn_stays_out_of_the_subagent(
    tmp_path: Path, sock_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    go = asyncio.Event()
    provider = FakeProvider([])
    routes(
        provider,
        [
            tool_turn("read_file", {"path": "notes.txt"}),
            tool_turn("shell", {"command": "echo hi"}),
            text_turn("done"),
        ],
        go,
    )
    async with daemon(tmp_path, sock_path, provider, **SPAWN_PASSES) as (app, cli, _):
        same_as_chat(tmp_path)  # `full` would be more than this chat, and card
        files = SessionFiles()
        await app.store.ensure_session(PARENT, "cli")
        files.set_tools_off(PARENT, {"shell": "owner"})
        await app.dispatcher.handle(owner("cli", PARENT, SPAWN))
        await until(lambda: len(sub_calls(provider)) == 1)
        files.set_tools_off(PARENT, {})
        go.set()
        await until(lambda: len(sub_calls(provider)) == 3)
        assert not any("approve tool call shell" in text for _, text in cli.sent)
    before, after, _ = offered_to_sub(provider)
    assert "shell" not in before
    assert "shell" not in after
    # Refused before the gate, so it is never audited or carded.
    audit = (tmp_path / "audit.jsonl").read_text().splitlines()
    assert not any(json.loads(line).get("tool") == "shell" for line in audit)


async def test_the_spawn_tool_lists_the_groups_the_chat_can_pass_on(
    tmp_path: Path, sock_path: Path
) -> None:
    provider = FakeProvider([])
    provider.route(SPAWN, [text_turn("looked")])
    async with daemon(tmp_path, sock_path, provider, **SPAWN_PASSES) as (app, _, _):
        await app.dispatcher.handle(owner("cli", PARENT, SPAWN))
        await until(lambda: any(SPAWN in json.dumps(c) for c in provider.calls))
    parent = next(
        specs
        for call, specs in zip(provider.calls, provider.tool_specs, strict=True)
        if SPAWN in json.dumps(call)
    )
    [spec] = [s for s in parent if s.name == "spawn_agent"]
    assert "- readonly: this chat's read-only tools" in spec.description
    assert "- full: everything this chat has" in spec.description
