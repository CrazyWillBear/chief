"""Async, two-way subagents through the real wiring (PRD #308).

Each session and the subagent get their own FakeProvider route: the subagent's
is keyed on its definition prompt, which only its own system message carries.
Parent routes are listed latest-first, since each turn's transcript holds every
marker before it. Run ids are pinned (``new_run_id`` patched) so a parent's
script can address its subagent.
"""

import asyncio
import json
import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import pytest

from chief.agent.stoppable import STOPPED_TEXT
from chief.agent.tool_sets import ToolSets
from chief.boot.app import App, build_app
from chief.config import ProfileSpec, ToolProfile
from chief.entrypoint import deliver_subagent_notices
from chief.install.update_tool import register_update_tool
from chief.peers.envelope import PeerMessage
from chief.persistence.state_dir import state_dir
from chief.recipients import Recipients
from chief.restart.controller import RestartController
from chief.subagents.notices import take_notices, write_notices
from chief.subagents.pool import SubagentPool
from tests.boot.test_app import boot, make_config, shutdown
from tests.fakes import (
    CapturingAdapter,
    FakeProvider,
    disk_settings,
    text_turn,
    tool_turn,
)
from tests.install.test_update import _head, _release, box, upstream
from tests.peers.test_peers import Ticks, mail_in, owner, running, user_texts

__all__ = ["box", "upstream"]  # fixtures, borrowed from the update tests

SUB = "sub:cli:a:abc123"
SUB_PROMPT = "You are a focused researcher."
AGENT_MD = f"""---
name: researcher
description: Reads things and summarizes.
permission_groups: [full]
---
{SUB_PROMPT}
"""
# The subagent's call after its parent answered "2024" (as json.dumps shows the
# header's newline), so a test can hold that call until the parent is idle.
ANSWERED = r"from session cli:a]\n2024"
# The subagent's call after it asked its parent, whose own calls never hold these
# arguments.
ASKED = json.dumps(json.dumps({"text": "which year?"}))[1:-1]


@pytest.fixture(autouse=True)
def _pinned_run_id(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        "chief.subagents.pool.new_run_id", lambda parent: f"sub:{parent}:abc123"
    )


def spawn(task: str = "dig into it", **extra: Any) -> list[Any]:
    return tool_turn("spawn_agent", {"name": "researcher", "task": task, **extra})


@asynccontextmanager
async def daemon(
    tmp_path: Path, sock_path: Path, provider: FakeProvider, **overrides: Any
) -> AsyncIterator[tuple[App, CapturingAdapter, Ticks]]:
    agents = tmp_path / "agents"
    agents.mkdir()
    (agents / "researcher.md").write_text(AGENT_MD)
    async with running(
        tmp_path, sock_path, provider, agents_dir=agents, **overrides
    ) as (app, _device, _web):
        cli = CapturingAdapter("cli")
        app.dispatcher.register(cli)
        yield app, cli, Ticks(app)


def chief_said(cli: CapturingAdapter) -> list[str]:
    return [text for _t, text in cli.sent if not text.startswith("⚙")]


def sub_calls(provider: FakeProvider) -> list[list[dict[str, Any]]]:
    return [c for c in provider.calls if SUB_PROMPT in json.dumps(c)]


def parent_calls(provider: FakeProvider, marker: str) -> list[list[dict[str, Any]]]:
    return [
        c
        for c in provider.calls
        if marker in json.dumps(c) and SUB_PROMPT not in json.dumps(c)
    ]


def tool_results(call: list[dict[str, Any]]) -> list[str]:
    """Tool results minus any <hook> block above them."""
    return [
        str(m["content"]).split("</hook>\n\n")[-1] for m in call if m["role"] == "tool"
    ]


#: ``spawn_agent`` left unscreened: with no screen backend in tests its results
#: would be withheld.
SPAWN_PASSES: dict[str, Any] = {"typesafe_screen_tools": ("shell", "mcp_*")}


async def until(predicate: Any) -> None:
    async def loop() -> None:
        while not predicate():
            # Not 0: spinning starves the database's worker thread.
            await asyncio.sleep(0.001)

    await asyncio.wait_for(loop(), timeout=5)


def pool(app: App) -> SubagentPool:
    assert app.peers is not None
    return app.peers.pool


async def test_spawn_returns_at_once_and_the_result_arrives_as_a_message(
    tmp_path: Path, sock_path: Path
) -> None:
    hold = asyncio.Event()
    provider = FakeProvider([])
    provider.route(SUB_PROMPT, [text_turn("findings: 42")], hold=hold)
    provider.route("from subagent", [text_turn("the answer is 42")])
    provider.route("WHILE-WAITING", [text_turn("still here")])
    provider.route("SPAWN-IT", [spawn(), text_turn("spawned it")])
    async with daemon(tmp_path, sock_path, provider, **SPAWN_PASSES) as (
        app,
        cli,
        ticks,
    ):
        await app.dispatcher.handle(owner("cli", "cli:a", "SPAWN-IT"))
        spawned = tool_results(parent_calls(provider, "SPAWN-IT")[1])[0]
        assert spawned.startswith(f"spawned {SUB} (researcher)")
        # The subagent is still mid-turn, yet the parent answers the owner.
        await app.dispatcher.handle(owner("cli", "cli:a", "WHILE-WAITING"))
        assert chief_said(cli) == ["spawned it", "still here"]
        hold.set()
        await ticks.wait("cli:a", 3)
        assert chief_said(cli)[-1] == "the answer is 42"
        result = (await user_texts(app, "cli:a"))[-1]
        assert f"from subagent {SUB} (researcher)]" in result
        assert "findings: 42" in result
        assert pool(app).live() == []
        # The subagent ran under the core preamble plus its own prompt.
        system = sub_calls(provider)[0][0]["content"]
        assert "send_msg" in system and SUB_PROMPT in system


async def test_a_subagent_spawned_after_a_global_change_runs_on_the_new_default(
    tmp_path: Path, sock_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    provider = FakeProvider([])
    provider.route(SUB_PROMPT, [text_turn("findings: 42")])
    provider.route("from subagent", [text_turn("the answer is 42")])
    provider.route("SPAWN-IT", [spawn(), text_turn("spawned it")])
    async with daemon(tmp_path, sock_path, provider, **SPAWN_PASSES) as (
        app,
        cli,
        _ticks,
    ):
        await app.dispatcher.handle(owner("cli", "cli:a", "/model-global big/model"))
        await app.dispatcher.handle(owner("cli", "cli:a", "SPAWN-IT"))
        await until(lambda: "the answer is 42" in chief_said(cli))
        models = [
            m
            for c, m in zip(provider.calls, provider.models, strict=True)
            if SUB_PROMPT in json.dumps(c)
        ]
        assert models == ["big/model"]


async def test_a_spawn_model_and_effort_reach_the_subagent_through_boot(
    tmp_path: Path, sock_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    provider = FakeProvider([])
    provider.route(SUB_PROMPT, [text_turn("findings: 42")])
    provider.route("from subagent", [text_turn("the answer is 42")])
    provider.route(
        "SPAWN-PINNED",
        [spawn(model="vendor/pick", effort="high"), text_turn("spawned it")],
    )
    async with daemon(tmp_path, sock_path, provider, **SPAWN_PASSES) as (
        app,
        cli,
        _ticks,
    ):
        await app.dispatcher.handle(owner("cli", "cli:a", "SPAWN-PINNED"))
        await until(lambda: "the answer is 42" in chief_said(cli))
        subcalls = [
            (m, s.effort)
            for c, m, s in zip(
                provider.calls, provider.models, provider.samplings, strict=True
            )
            if SUB_PROMPT in json.dumps(c)
        ]
        assert subcalls == [("vendor/pick", "high")]


@pytest.mark.parametrize("group", ["lean", "file-ops"])
async def test_a_spawn_takes_a_group_as_it_is_now_built_in_ones_too(
    tmp_path: Path, sock_path: Path, monkeypatch: pytest.MonkeyPatch, group: str
) -> None:
    monkeypatch.chdir(tmp_path)
    provider = FakeProvider([])
    provider.route(SUB_PROMPT, [text_turn("findings: 42")])
    provider.route("from subagent", [text_turn("the answer is 42")])
    provider.route("SPAWN", [spawn(permission_groups=[group]), text_turn("spawned it")])
    lean = {"lean": ToolProfile(allow=("shell",))}
    built: list[ToolSets] = []

    def build(*args: Any) -> ToolSets:
        built.append(ToolSets(*args))
        return built[-1]

    monkeypatch.setattr("chief.boot.app.ToolSets", build)
    async with daemon(
        tmp_path, sock_path, provider, tool_profiles=lean, **SPAWN_PASSES
    ) as (app, cli, _ticks):
        built[0].set_profiles({"lean": ToolProfile(allow=("read_file",))})
        await app.dispatcher.handle(owner("cli", "cli:a", "SPAWN"))
        await until(lambda: "the answer is 42" in chief_said(cli))
    offered = [
        {spec.name for spec in specs}
        for call, specs in zip(provider.calls, provider.tool_specs, strict=True)
        if SUB_PROMPT in json.dumps(call)
    ]
    files = (
        {"read_file"} if group == "lean" else {"read_file", "write_file", "edit_file"}
    )
    assert offered == [files | {"send_msg", "finish"}]


async def test_a_spawn_group_and_deny_shape_the_subagent_tools_through_boot(
    tmp_path: Path, sock_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    provider = FakeProvider([])
    provider.route(SUB_PROMPT, [text_turn("findings: 42")])
    provider.route("from subagent", [text_turn("the answer is 42")])
    provider.route(
        "SPAWN-LEAN",
        [
            spawn(permission_groups=["lean"], deny_tools=["read_file"]),
            text_turn("spawned it"),
        ],
    )
    lean = {"lean": ToolProfile(allow=("read_*", "load_*", "shell"), deny=("shell",))}
    async with daemon(
        tmp_path, sock_path, provider, tool_profiles=lean, **SPAWN_PASSES
    ) as (app, cli, _ticks):
        await app.dispatcher.handle(owner("cli", "cli:a", "SPAWN-LEAN"))
        await until(lambda: "the answer is 42" in chief_said(cli))
    offered = [
        {spec.name for spec in specs}
        for call, specs in zip(provider.calls, provider.tool_specs, strict=True)
        if SUB_PROMPT in json.dumps(call)
    ]
    assert offered == [{"load_skill", "send_msg", "finish"}]
    # The read_only audit (#402): the gate auto-approves exactly these.
    parent = provider.tool_specs[0]
    assert {spec.name for spec in parent if spec.read_only} == {
        "read_file",
        "load_skill",
        "approval_result",
    }


async def test_question_answer_then_finish(tmp_path: Path, sock_path: Path) -> None:
    resume = asyncio.Event()  # pins the result to after the parent's answer turn
    provider = FakeProvider([])
    provider.route(
        ANSWERED, [tool_turn("finish", {"result": "the 2024 numbers"})], hold=resume
    )
    go = asyncio.Event()
    provider.route(
        SUB_PROMPT,
        [
            tool_turn("send_msg", {"text": "which year?"}),
            text_turn("waiting on my parent"),
        ],
        hold=go,
    )
    provider.route("the 2024 numbers", [text_turn("report: the 2024 numbers")])
    provider.route(
        "which year?",
        [
            tool_turn("send_msg", {"to": SUB, "text": "2024"}),
            text_turn("answered"),
        ],
    )
    provider.route("ASK-FLOW", [spawn(), text_turn("spawned")])
    async with daemon(tmp_path, sock_path, provider) as (app, cli, ticks):
        await app.dispatcher.handle(owner("cli", "cli:a", "ASK-FLOW"))
        go.set()
        await ticks.wait("cli:a", 2)
        resume.set()
        await ticks.wait("cli:a", 3)
        assert chief_said(cli) == ["spawned", "answered", "report: the 2024 numbers"]
        assert len(sub_calls(provider)) == 3  # finish costs no further call
        assert pool(app).live() == []


async def test_wait_mode_returns_early_on_a_question(
    tmp_path: Path, sock_path: Path
) -> None:
    resume = asyncio.Event()
    provider = FakeProvider([])
    provider.route(
        ANSWERED, [tool_turn("finish", {"result": "done for 2024"})], hold=resume
    )
    provider.route(
        SUB_PROMPT,
        [
            tool_turn("send_msg", {"text": "which year?"}),
            text_turn("waiting"),
        ],
    )
    provider.route("done for 2024", [text_turn("got the result")])
    provider.route(
        "WAIT-FLOW",
        [
            spawn(wait=True),
            tool_turn("send_msg", {"to": SUB, "text": "2024"}, call_id="c2"),
            text_turn("answered it"),
        ],
    )
    async with daemon(tmp_path, sock_path, provider, **SPAWN_PASSES) as (
        app,
        cli,
        ticks,
    ):
        await app.dispatcher.handle(owner("cli", "cli:a", "WAIT-FLOW"))
        resume.set()
        await ticks.wait("cli:a", 2)
        interrupt = tool_results(parent_calls(provider, "WAIT-FLOW")[1])[0]
        assert interrupt == (
            f"subagent {SUB} asks: which year? — still running, reply with "
            f"send_msg(to={SUB})"
        )
        assert chief_said(cli) == ["answered it", "got the result"]


async def test_an_idle_subagent_is_killed_and_the_parent_told(
    tmp_path: Path, sock_path: Path
) -> None:
    provider = FakeProvider([])
    go = asyncio.Event()
    # Pins the idling to after the parent's turn on the question: a kill notice
    # that arrives during it joins that turn, and no third one comes.
    answered = asyncio.Event()
    provider.route(ASKED, [text_turn("halfway there")], hold=answered)
    provider.route(
        SUB_PROMPT, [tool_turn("send_msg", {"text": "which year?"})], hold=go
    )
    provider.route("killed: idle", [text_turn("it timed out")])
    provider.route("which year?", [text_turn("not answering")])
    provider.route("IDLE-FLOW", [spawn(task="the idle task"), text_turn("spawned")])
    async with daemon(tmp_path, sock_path, provider) as (app, cli, ticks):
        pool(app).idle_timeout = 0.05
        await app.dispatcher.handle(owner("cli", "cli:a", "IDLE-FLOW"))
        go.set()
        await ticks.wait("cli:a", 2)
        answered.set()
        await ticks.wait("cli:a", 3)
        notice = (await user_texts(app, "cli:a"))[-1]
        assert "killed: idle" in notice
        assert "task: the idle task" in notice
        assert "last progress: halfway there" in notice
        assert chief_said(cli)[-1] == "it timed out"
        assert pool(app).live() == []


async def test_owner_tasks_and_cancel_notify_the_parent(
    tmp_path: Path, sock_path: Path
) -> None:
    hold = asyncio.Event()
    provider = FakeProvider([])
    provider.route(SUB_PROMPT, [text_turn("never seen")], hold=hold)
    provider.route("cancelled by owner", [text_turn("ok, dropped it")])
    provider.route("CANCEL-FLOW", [spawn(task="a long job"), text_turn("spawned")])
    async with daemon(tmp_path, sock_path, provider) as (app, cli, ticks):
        await app.dispatcher.handle(owner("cli", "cli:a", "CANCEL-FLOW"))
        await until(lambda: sub_calls(provider))
        await app.dispatcher.handle(owner("cli", "cli:z", "/tasks"))
        thread, listing = cli.sent[-1]
        assert thread == "cli:z"
        assert SUB in listing and "cli:a" in listing
        assert "researcher" in listing and "running" in listing
        assert "a long job" in listing
        await app.dispatcher.handle(owner("cli", "cli:z", f"/cancel {SUB}"))
        assert cli.sent[-1] == ("cli:z", f"cancelled {SUB}")
        await ticks.wait("cli:a", 2)
        assert "cancelled by owner" in (await user_texts(app, "cli:a"))[-1]
        assert chief_said(cli)[-1] == "ok, dropped it"
        await app.dispatcher.handle(owner("cli", "cli:z", "/cancel sub:nope"))
        assert cli.sent[-1] == ("cli:z", "no running subagent sub:nope")
        await app.dispatcher.handle(owner("cli", "cli:z", "/tasks"))
        assert cli.sent[-1] == ("cli:z", "no subagents running")


async def test_parent_lists_and_cancels_its_own_subagents(
    tmp_path: Path, sock_path: Path
) -> None:
    hold = asyncio.Event()
    provider = FakeProvider([])
    provider.route(SUB_PROMPT, [text_turn("never seen")], hold=hold)
    provider.route(
        "TOOL-FLOW",
        [
            spawn(task="background job"),
            tool_turn("spawn_agent", {"action": "list"}, call_id="c2"),
            tool_turn("spawn_agent", {"action": "cancel", "id": SUB}, call_id="c3"),
            text_turn("cancelled it"),
        ],
    )
    async with daemon(tmp_path, sock_path, provider, **SPAWN_PASSES) as (
        app,
        cli,
        _ticks,
    ):
        await app.dispatcher.handle(owner("cli", "cli:a", "TOOL-FLOW"))
        last = parent_calls(provider, "TOOL-FLOW")[-1]
        results = tool_results(last)
        assert SUB in results[1] and "background job" in results[1]
        assert results[2] == f"cancelled {SUB}"
        # Cancel waits for the run to wind down, so its notice reached the
        # still-running parent turn at that turn's next tool step.
        assert "cancelled by parent" in str(last[-1]["content"])
        assert chief_said(cli) == ["cancelled it"]
        assert pool(app).live() == []


async def test_a_session_cannot_cancel_or_message_another_sessions_subagent(
    tmp_path: Path, sock_path: Path
) -> None:
    hold = asyncio.Event()
    provider = FakeProvider([])
    provider.route(SUB_PROMPT, [text_turn("done")], hold=hold)
    provider.route(
        "B-FLOW",
        [
            tool_turn("spawn_agent", {"action": "cancel", "id": SUB}),
            tool_turn("send_msg", {"to": SUB, "text": "hi"}, call_id="c2"),
            text_turn("tried"),
        ],
    )
    provider.route("A-FLOW", [spawn(), text_turn("spawned")])
    async with daemon(tmp_path, sock_path, provider, **SPAWN_PASSES) as (
        app,
        _cli,
        _ticks,
    ):
        await app.dispatcher.handle(owner("cli", "cli:a", "A-FLOW"))
        await app.dispatcher.handle(owner("cli", "cli:b", "B-FLOW"))
        results = tool_results(parent_calls(provider, "B-FLOW")[-1])
        assert results[0] == f"error: no running subagent of yours named '{SUB}'"
        assert results[1] == f"error: no live subagent of yours named '{SUB}'"
        assert [r.id for r in pool(app).live()] == [SUB]


async def test_subagent_may_only_message_its_parent(
    tmp_path: Path, sock_path: Path
) -> None:
    provider = FakeProvider([])
    go = asyncio.Event()
    provider.route(
        SUB_PROMPT,
        [
            tool_turn("send_msg", {"to": "cli:b", "text": "psst"}),
            text_turn("fine"),
        ],
        hold=go,
    )
    provider.route("from subagent", [text_turn("ok")])
    provider.route("SCOPE-FLOW", [spawn(), text_turn("spawned")])
    async with daemon(tmp_path, sock_path, provider) as (app, _cli, ticks):
        await app.dispatcher.handle(owner("cli", "cli:a", "SCOPE-FLOW"))
        go.set()
        await ticks.wait("cli:a", 2)
        refused = tool_results(sub_calls(provider)[1])[0]
        assert refused.startswith("error: a subagent can only message its parent")
        assert await user_texts(app, "cli:b") == []


async def test_clearing_the_parent_cancels_its_subagents_silently(
    tmp_path: Path, sock_path: Path
) -> None:
    hold = asyncio.Event()
    provider = FakeProvider([])
    provider.route(SUB_PROMPT, [text_turn("never seen")], hold=hold)
    provider.route("ORPHAN-FLOW", [spawn(), text_turn("spawned")])
    async with daemon(tmp_path, sock_path, provider) as (app, _cli, _ticks):
        await app.dispatcher.handle(owner("cli", "cli:a", "ORPHAN-FLOW"))
        await until(lambda: sub_calls(provider))
        await app.dispatcher.handle(owner("cli", "cli:a", "/clear"))
        await until(lambda: pool(app).live() == [])
        assert await user_texts(app, "cli:a") == []  # no notice: silent
        audit = [
            json.loads(line)
            for line in (tmp_path / "audit.jsonl").read_text().splitlines()
        ]
        [cancelled] = [e for e in audit if e["kind"] == "subagent_cancelled"]
        assert cancelled["id"] == SUB and cancelled["parent"] == "cli:a"


async def test_subagent_tool_calls_are_gated_carded_on_the_parent_and_audited(
    tmp_path: Path, sock_path: Path
) -> None:
    create = {
        "action": "create",
        "description": "x",
        "spec": "0 9 * * *",
        "prompt": "hi",
    }
    provider = FakeProvider([])
    go = asyncio.Event()
    provider.route(
        SUB_PROMPT, [tool_turn("schedule", create), text_turn("denied")], hold=go
    )
    provider.route("from subagent", [text_turn("ok")])
    provider.route("GATE-FLOW", [spawn(), text_turn("spawned")])
    # ``schedule`` is allowed outright; listing it makes a call that cards.
    carding = {"gate_always_ask": ("schedule",)}
    async with daemon(tmp_path, sock_path, provider, **carding) as (app, cli, ticks):
        await app.dispatcher.handle(owner("cli", "cli:a", "GATE-FLOW"))
        go.set()
        await until(lambda: any("approve tool call schedule" in t for _, t in cli.sent))
        card_thread = next(t for t, x in cli.sent if "approve tool call" in x)
        assert card_thread == "cli:a"
        await app.dispatcher.handle(owner("cli", "cli:a", "no 1"))
        await ticks.wait("cli:a", 2)
        assert await app.cron_service.list_enabled() == []
        entries = [
            json.loads(line)
            for line in (tmp_path / "audit.jsonl").read_text().splitlines()
        ]
        [gated] = [e for e in entries if e.get("tool") == "schedule"]
        assert gated["subagent"] == SUB and gated["outcome"] == "always_ask+card:deny"
        assert gated["thread"] == "cli:a"
        # No per-call announcements for subagent calls.
        assert not any(t.startswith("⚙ schedule") for _, t in cli.sent)


async def test_idle_subagents_hold_no_slot(
    tmp_path: Path, sock_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ids = iter(["sub:cli:a:first1", "sub:cli:a:second"])
    monkeypatch.setattr("chief.subagents.pool.new_run_id", lambda p: next(ids))
    second_task = json.dumps({"role": "user", "content": "--- turn 1 ---\nSECOND-JOB"})[
        1:-1
    ]
    provider = FakeProvider([])
    # Keyed on the second run's own task message: the parent's transcript also
    # names the task, but only inside the spawn call's json-encoded arguments.
    first_go, second_go = asyncio.Event(), asyncio.Event()
    provider.route(second_task, [text_turn("second done")], hold=second_go)
    provider.route(
        SUB_PROMPT,
        [
            tool_turn("send_msg", {"text": "question from first"}),
            text_turn("idle now"),
        ],
        hold=first_go,
    )
    provider.route("second done", [text_turn("ok")])
    provider.route("CAP-TWO", [spawn(task="SECOND-JOB"), text_turn("spawned second")])
    provider.route("question from first", [text_turn("later")])
    provider.route("CAP-FLOW", [spawn(task="FIRST-JOB"), text_turn("spawned first")])
    async with daemon(tmp_path, sock_path, provider, subagents_max_concurrent=1) as (
        app,
        _cli,
        ticks,
    ):
        await app.dispatcher.handle(owner("cli", "cli:a", "CAP-FLOW"))
        first_go.set()
        await ticks.wait("cli:a", 2)  # first asked its question and went idle
        # The idle first run holds no slot, so the second runs to completion.
        await app.dispatcher.handle(owner("cli", "cli:a", "CAP-TWO"))
        second_go.set()
        await ticks.wait("cli:a", 4)
        assert [r.id for r in pool(app).live()] == ["sub:cli:a:first1"]


async def test_restart_kills_subagents_and_the_parent_hears_after_boot(
    tmp_path: Path, sock_path: Path
) -> None:
    hold = asyncio.Event()
    provider = FakeProvider([])
    provider.route(SUB_PROMPT, [text_turn("never seen")], hold=hold)
    provider.route("RESTART-FLOW", [spawn(task="the doomed job"), text_turn("spawned")])
    async with daemon(tmp_path, sock_path, provider) as (app, _cli, _ticks):
        await app.dispatcher.handle(owner("cli", "cli:a", "RESTART-FLOW"))
        await until(lambda: sub_calls(provider))
        assert app.peers is not None
        app.peers.pre_restart()
    # A fresh daemon on the same data dir: the notice wakes the parent.
    config = make_config(tmp_path, sock_path)
    app2, streams = await boot(config, FakeProvider([text_turn("will respawn")]))
    try:
        ticks = Ticks(app2)
        await deliver_subagent_notices(app2, state_dir(config.db_path))
        await ticks.wait("cli:a")
        notice = (await user_texts(app2, "cli:a"))[-1]
        assert "mail_id" in (await app2.store.load("cli:a"))[-2]  # a saved row
        assert f"from subagent {SUB} (researcher)]" in notice
        assert "killed by restart" in notice
        assert "task: the doomed job" in notice
        assert not (state_dir(config.db_path) / "subagent_notices.json").exists()
    finally:
        await shutdown(app2, streams)


async def test_build_app_exposes_the_pool(tmp_path: Path, sock_path: Path) -> None:
    app = await build_app(make_config(tmp_path, sock_path), provider=FakeProvider([]))
    assert app.peers is not None
    assert app.peers.pool.live() == []
    await app.engine.dispose()


async def test_a_subagent_cannot_act_as_its_parent_through_native_tools(
    tmp_path: Path, sock_path: Path
) -> None:
    # The run's context (parent thread + run id) drives gating and audit, but
    # a native tool must not get it: switch_model would re-model the parent,
    # shell would move the parent's persistent cwd.
    provider = FakeProvider([])
    go = asyncio.Event()
    provider.route(
        SUB_PROMPT,
        [tool_turn("switch_model", {"model": "acme/other"}), text_turn("tried")],
        hold=go,
    )
    provider.route("from subagent", [text_turn("ok")])
    provider.route("NATIVE-CTX", [spawn(), text_turn("spawned")])
    async with daemon(tmp_path, sock_path, provider) as (app, cli, ticks):
        await app.dispatcher.handle(owner("cli", "cli:a", "NATIVE-CTX"))
        go.set()
        await until(
            lambda: any("approve tool call switch_model" in t for _, t in cli.sent)
        )
        await app.dispatcher.handle(owner("cli", "cli:a", "yes 1"))
        await until(lambda: len(sub_calls(provider)) >= 2)
        result = tool_results(sub_calls(provider)[1])[-1]
        assert result == "error: switch_model needs a session context"
        assert disk_settings("cli:a").get("model") is None


async def test_pre_restart_hooks_run_before_the_exec_and_cannot_block_it() -> None:
    order: list[str] = []
    controller = RestartController(lambda: order.append("exec"))

    def broken() -> None:
        raise RuntimeError("disk full")

    controller.add_pre_restart(broken)
    controller.add_pre_restart(lambda: order.append("hook"))
    controller.request()
    await controller.fire_if_requested()
    assert order == ["hook", "exec"]


def test_stale_or_corrupt_notices_are_dropped(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    entry = {"parent_key": "cli:a", "parent_channel": "cli", "text": "t"}
    write_notices(tmp_path, [entry])
    assert take_notices(tmp_path) == [entry]
    write_notices(tmp_path, [entry])
    real = time.time()
    monkeypatch.setattr("chief.restart.notice.time.time", lambda: real + 3600)
    assert take_notices(tmp_path) == []
    (tmp_path / "subagent_notices.json").write_text("{not json")
    assert take_notices(tmp_path) == []
    assert not (tmp_path / "subagent_notices.json").exists()
    write_notices(tmp_path, [])  # nothing live: no file at all
    assert not (tmp_path / "subagent_notices.json").exists()


@asynccontextmanager
async def saving_a_result(
    tmp_path: Path, sock_path: Path, provider: FakeProvider
) -> AsyncIterator[tuple[App, CapturingAdapter, Ticks, asyncio.Event]]:
    """A daemon whose subagent finished, its result held just before the save."""
    provider.route(SUB_PROMPT, [text_turn("findings: 42")])
    provider.route("from subagent", [text_turn("the answer is 42")])
    provider.route("SPAWN-IT", [spawn(), text_turn("spawned it")])
    async with daemon(tmp_path, sock_path, provider, **SPAWN_PASSES) as (
        app,
        cli,
        ticks,
    ):
        real_deliver = pool(app)._deliver
        saving, release = asyncio.Event(), asyncio.Event()

        async def held(message: PeerMessage, channel: str, rendered: str) -> None:
            saving.set()
            await release.wait()
            await real_deliver(message, channel, rendered)

        pool(app)._deliver = held
        await app.dispatcher.handle(owner("cli", "cli:a", "SPAWN-IT"))
        await asyncio.wait_for(saving.wait(), timeout=5)
        yield app, cli, ticks, release


async def test_a_result_being_saved_can_be_neither_cancelled_nor_messaged(
    tmp_path: Path, sock_path: Path
) -> None:
    async with saving_a_result(tmp_path, sock_path, FakeProvider([])) as (
        app,
        cli,
        ticks,
        release,
    ):
        assert app.peers is not None
        sent = await app.peers.router.send("cli:a", Recipients((SUB,)), "more")
        assert sent == f"error: no live subagent of yours named '{SUB}'"
        await app.dispatcher.handle(owner("cli", "cli:z", "/tasks"))
        assert cli.sent[-1] == ("cli:z", "no subagents running")
        await app.dispatcher.handle(owner("cli", "cli:z", f"/cancel {SUB}"))
        assert cli.sent[-1] == ("cli:z", f"no running subagent {SUB}")
        release.set()
        await ticks.wait("cli:a", 2)
        [result] = await mail_in(app, "cli:a")
        assert "findings: 42" in result["content"]


async def test_clearing_the_parent_while_a_result_is_saved_drops_it(
    tmp_path: Path, sock_path: Path
) -> None:
    async with saving_a_result(tmp_path, sock_path, FakeProvider([])) as (
        app,
        _cli,
        _ticks,
        release,
    ):
        await app.dispatcher.handle(owner("cli", "cli:a", "/clear"))
        await until(lambda: pool(app).live(ending=True) == [])
        release.set()
        assert await app.store.unread_mail("cli:a") == []
        assert await user_texts(app, "cli:a") == []


async def test_a_run_being_reported_is_not_live_but_kept_for_a_restart(
    tmp_path: Path, sock_path: Path
) -> None:
    async with saving_a_result(tmp_path, sock_path, FakeProvider([])) as (
        app,
        _cli,
        _ticks,
        release,
    ):
        subagents = pool(app)
        assert subagents.live("cli:a") == [] and subagents.get(SUB) is None
        assert [run.id for run in subagents.live("cli:a", ending=True)] == [SUB]
        [notice] = subagents.snapshot_for_restart()
        assert notice["parent_key"] == "cli:a"
        assert "killed by restart" in notice["text"]
        release.set()


def waiting_routes(provider: FakeProvider, hold: asyncio.Event) -> None:
    """Script a parent that spawns a slow subagent, then asks for a restart.

    Routes are matched in the order given, so each later marker is listed first.
    """
    provider.route(SUB_PROMPT, [text_turn("findings: 42")], hold=hold)
    provider.route("from subagent", [text_turn("noted")])
    provider.route("SECOND-SPAWN", [spawn(task="second job"), text_turn("refused")])
    provider.route(
        "RESTART-IT",
        [tool_turn("restart", {"reason": "reload"}), text_turn("restart queued")],
    )
    provider.route("SPAWN-IT", [spawn(), text_turn("spawned it")])


#: ``restart`` needs approval, as the owner's config grants it.
RESTART_APPROVED = {
    "gate_approved": ("send_msg", "read_file", "spawn_agent", "restart")
}


async def test_a_restart_waits_for_a_running_subagent_and_refuses_new_ones(
    tmp_path: Path, sock_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    execs: list[bool] = []
    monkeypatch.setattr(
        "chief.restart.controller.restart_daemon", lambda: execs.append(True)
    )
    hold = asyncio.Event()
    provider = FakeProvider([])
    waiting_routes(provider, hold)
    async with daemon(
        tmp_path, sock_path, provider, **SPAWN_PASSES, **RESTART_APPROVED
    ) as (
        app,
        _cli,
        ticks,
    ):
        await app.dispatcher.handle(owner("cli", "cli:a", "SPAWN-IT"))
        await until(lambda: sub_calls(provider) != [])
        await ticks.wait("cli:a", 1)
        await app.dispatcher.handle(owner("cli", "cli:a", "RESTART-IT"))
        await ticks.wait("cli:a", 2)
        assert app.restart is not None and app.restart.waiting()
        await app.dispatcher.handle(owner("cli", "cli:a", "SECOND-SPAWN"))
        await ticks.wait("cli:a", 3)
        refusals = [
            r
            for call in parent_calls(provider, "SECOND-SPAWN")
            for r in tool_results(call)
            if r.startswith("error: a restart is waiting")
        ]
        assert refusals and len(pool(app).live()) == 1
        assert execs == []  # the subagent still runs: nothing restarts yet
        hold.set()
        await until(lambda: execs == [True])
    assert execs == [True]


async def test_a_shutdown_while_a_restart_waits_never_restarts(
    tmp_path: Path, sock_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    execs: list[bool] = []
    monkeypatch.setattr(
        "chief.restart.controller.restart_daemon", lambda: execs.append(True)
    )
    provider = FakeProvider([])
    waiting_routes(provider, asyncio.Event())  # the subagent never finishes
    async with daemon(
        tmp_path, sock_path, provider, **SPAWN_PASSES, **RESTART_APPROVED
    ) as (
        app,
        _cli,
        ticks,
    ):
        await app.dispatcher.handle(owner("cli", "cli:a", "SPAWN-IT"))
        await until(lambda: sub_calls(provider) != [])
        await ticks.wait("cli:a", 1)
        await app.dispatcher.handle(owner("cli", "cli:a", "RESTART-IT"))
        await ticks.wait("cli:a", 2)
        assert app.restart is not None and app.restart.waiting()
    assert execs == []


async def test_a_restart_with_a_broken_config_is_dropped_and_the_owner_told(
    tmp_path: Path, sock_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    (tmp_path / "config.yaml").write_text("models:\n  default: test-model\n")
    execs: list[bool] = []
    monkeypatch.setattr(
        "chief.restart.controller.restart_daemon", lambda: execs.append(True)
    )
    hold = asyncio.Event()
    provider = FakeProvider([])
    waiting_routes(provider, hold)
    async with daemon(
        tmp_path, sock_path, provider, **SPAWN_PASSES, **RESTART_APPROVED
    ) as (
        app,
        _cli,
        ticks,
    ):
        await app.dispatcher.handle(owner("cli", "cli:a", "SPAWN-IT"))
        await until(lambda: sub_calls(provider) != [])
        await ticks.wait("cli:a", 1)
        await app.dispatcher.handle(owner("cli", "cli:a", "RESTART-IT"))
        await ticks.wait("cli:a", 2)
        (tmp_path / "config.yaml").write_text("subagents:\n  restart_wait_s: -5\n")
        hold.set()
        web = app.dispatcher.adapter("web")  # the owner's primary surface here
        assert isinstance(web, CapturingAdapter)
        await until(lambda: any("Not restarted" in t for _, t in web.sent))
    assert execs == []


async def test_an_update_waits_for_a_subagent_and_its_report_outlives_the_restart(
    tmp_path: Path,
    sock_path: Path,
    box: Path,
    upstream: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    release = _release(upstream, "0.4.0", upstream / "README.md", "four\n")
    before = _head(box)
    monkeypatch.chdir(tmp_path)
    (tmp_path / "config.yaml").write_text(
        f"update:\n  source: {upstream}\npackages_repo: {tmp_path}/none\n"
    )
    monkeypatch.setattr("chief.boot.tools.code_dir", lambda: box)
    monkeypatch.setattr("chief.boot.peers.code_dir", lambda: box)
    assert register_update_tool.__kwdefaults__ is not None
    monkeypatch.setitem(register_update_tool.__kwdefaults__, "sync", lambda repo: None)
    execs: list[bool] = []
    monkeypatch.setattr(
        "chief.restart.controller.restart_daemon", lambda: execs.append(True)
    )
    hold = asyncio.Event()
    provider = FakeProvider([])
    provider.route("UPDATE-IT", [tool_turn("update", {}), text_turn("it waits")])
    waiting_routes(provider, hold)
    async with daemon(
        tmp_path, sock_path, provider, **SPAWN_PASSES, **RESTART_APPROVED
    ) as (app, _cli, ticks):
        await app.dispatcher.handle(owner("cli", "cli:a", "SPAWN-IT"))
        await until(lambda: sub_calls(provider) != [])
        await ticks.wait("cli:a", 1)
        await app.dispatcher.handle(owner("cli", "cli:a", "UPDATE-IT"))
        await ticks.wait("cli:a", 2)
        last = parent_calls(provider, "UPDATE-IT")[-1]
        assert "v0.4.0 is out" in tool_results(last)[-1]
        assert _head(box) == before and execs == []
        hold.set()
        await until(lambda: execs == [True])
        assert _head(box) == release
        # Kept for the next boot, which wakes the chat with it.
        assert ("cli:a", "cli") in await app.store.unread_threads()


async def test_a_handover_check_on_a_broken_config_tells_the_owner_once(
    tmp_path: Path, sock_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    (tmp_path / "config.yaml").write_text("models:\n  default: test-model\n")
    async with daemon(
        tmp_path, sock_path, FakeProvider([]), **SPAWN_PASSES, **RESTART_APPROVED
    ) as (app, _cli, _ticks):
        (tmp_path / "config.yaml").write_text("subagents:\n  restart_wait_s: -5\n")
        assert app.restart is not None
        # The desktop's handover asks again on every tick; the owner hears once.
        assert not await app.restart.startable()
        assert not await app.restart.startable()
        web = app.dispatcher.adapter("web")
        assert isinstance(web, CapturingAdapter)
        assert sum("Not restarted" in t for _, t in web.sent) == 1


async def test_stopping_a_turn_leaves_the_subagent_it_waits_for(
    tmp_path: Path, sock_path: Path
) -> None:
    hold = asyncio.Event()
    provider = FakeProvider([])
    provider.route(SUB_PROMPT, [text_turn("findings: 42")], hold=hold)
    provider.route("from subagent", [text_turn("the answer is 42")])
    provider.route("SPAWN-IT", [spawn(wait=True)])
    async with daemon(tmp_path, sock_path, provider, **SPAWN_PASSES) as (
        app,
        cli,
        ticks,
    ):
        turn = asyncio.create_task(
            app.dispatcher.handle(owner("cli", "cli:home", "SPAWN-IT"))
        )
        await until(lambda: bool(sub_calls(provider)))
        async with asyncio.timeout(5):
            await app.dispatcher.handle(owner("cli", "cli:home", "/stop"))
            await turn
        assert chief_said(cli) == [STOPPED_TEXT]
        hold.set()
        await until(lambda: "the answer is 42" in chief_said(cli))


async def test_a_spawn_profile_threshold_compacts_the_run_through_boot(
    tmp_path: Path, sock_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    for n in (1, 2):
        (tmp_path / f"big{n}.txt").write_text("x" * 40_000)
    (tmp_path / "prompt.md").write_text("WRITE-THE-NOTE")

    def read(n: int) -> list[Any]:
        return tool_turn("read_file", {"path": str(tmp_path / f"big{n}.txt")})

    provider = FakeProvider([])
    provider.route("WRITE-THE-NOTE", [text_turn("the note")])
    provider.route(SUB_PROMPT, [read(1), read(2), text_turn("findings: 42")])
    provider.route("from subagent", [text_turn("the answer is 42")])
    provider.route("SPAWN-SMALL", [spawn(model="Small"), text_turn("spawned it")])
    profiles = {
        "Everyday": ProfileSpec("test-model"),
        "Small": ProfileSpec("test-model", autocompact=4000),
    }
    async with daemon(
        tmp_path,
        sock_path,
        provider,
        model_profiles=profiles,
        default_profile="Everyday",
        compaction_windows={"test-model": 1_000_000},
        compaction_note_max_tokens=100,
        compaction_keep_recent=2,
        compaction_prompt_file=tmp_path / "prompt.md",
        **SPAWN_PASSES,
    ) as (app, cli, _ticks):
        await app.dispatcher.handle(owner("cli", "cli:a", "SPAWN-SMALL"))
        await until(lambda: "the answer is 42" in chief_said(cli))
    asked = [c for c in provider.calls if "WRITE-THE-NOTE" in str(c[-1]["content"])]
    assert len(asked) == 1
    assert "findings: 42" in json.dumps(provider.calls[-1])
