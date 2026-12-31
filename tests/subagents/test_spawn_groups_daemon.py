"""A subagent's tools follow its chat's changes made while it runs.

The chat may take tools away at any call, and a subagent never gains a tool its
chat did not offer at its spawn. Each test holds the subagent's first call,
changes the chat, then lets the subagent make its next call.
"""

import asyncio
import json
from collections.abc import Callable
from pathlib import Path

import pytest

from chief.persistence.session_files import SessionFiles
from tests.fakes import FakeProvider, Turn, text_turn, tool_turn
from tests.peers.test_peers import owner
from tests.subagents.test_subagents_async import (
    SPAWN_PASSES,
    SUB_PROMPT,
    daemon,
    spawn,
    sub_calls,
    until,
)

PARENT = "cli:a"
SPAWN = "SPAWN-GROUPS"


def offered_to_sub(provider: FakeProvider) -> list[set[str]]:
    """The tool names offered on each of the subagent's calls, in order."""
    return [
        {spec.name for spec in specs}
        for call, specs in zip(provider.calls, provider.tool_specs, strict=True)
        if SUB_PROMPT in json.dumps(call)
    ]


def routes(provider: FakeProvider, sub_script: list[Turn], go: asyncio.Event) -> None:
    provider.route(SUB_PROMPT, sub_script, hold=go)
    provider.route("from subagent", [text_turn("noted")])
    provider.route(SPAWN, [spawn(), text_turn("spawned")])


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
        files = SessionFiles()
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
