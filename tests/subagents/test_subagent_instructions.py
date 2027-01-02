"""A subagent's system message carries the owner's global Instructions (#387).

The pool-level tests run the real ``read_owner_file`` over a temp file. The
boot-level test runs the real ``build_peers`` wiring, with the two owner files
pointed at a temp instance dir and only the provider faked. Subagents get no
Soul and no session instructions.
"""

import asyncio
import json
from collections.abc import Callable
from functools import partial
from pathlib import Path
from unittest.mock import AsyncMock

import pytest

from chief.agent.prompt import INSTRUCTIONS_INTRO, read_owner_file, render_section
from chief.audit import AuditLog
from chief.subagents import PREAMBLE, AgentDef
from chief.subagents.drive import RunDeps
from chief.subagents.pool import SubagentPool
from chief.tools import ToolRegistry
from tests.fakes import FakeProvider, text_turn
from tests.peers.test_peers import owner
from tests.subagents.test_subagents_async import (
    SPAWN_PASSES,
    SUB_PROMPT,
    daemon,
    parent_calls,
    pool,
    spawn,
    sub_calls,
    until,
)

PROMPT = "Go research."
RESEARCHER = AgentDef(
    name="researcher",
    description=".",
    system_prompt=PROMPT,
    tools=(),
    model=None,
)


def make_pool(
    tmp_path: Path,
    provider: FakeProvider,
    instructions: Callable[[], str],
    restarting: Callable[[], bool] = lambda: False,
    slots: int = 1,
) -> SubagentPool:
    return SubagentPool(
        RunDeps(provider, lambda: "m", asyncio.Semaphore(slots)),
        lambda parent, channel, run_id, granted: ToolRegistry(),
        AsyncMock(),
        AuditLog(tmp_path / "audit.jsonl"),
        60.0,
        instructions,
        restarting=restarting,
    )


def section(text: str) -> str:
    return render_section("instructions", INSTRUCTIONS_INTRO, text)


async def first_system_message(tmp_path: Path, reader: Callable[[], str]) -> str:
    provider = FakeProvider([text_turn("done")])
    subagents = make_pool(tmp_path, provider, reader)
    try:
        await subagents.spawn("cli:a", "cli", RESEARCHER, "dig in")
        await until(lambda: len(provider.calls) == 1)
    finally:
        await subagents.aclose()
    return str(provider.calls[0][0]["content"])


async def test_global_instructions_sit_between_the_preamble_and_the_prompt(
    tmp_path: Path,
) -> None:
    notes = tmp_path / "Instructions.md"
    notes.write_text("Cite sources.")
    system = await first_system_message(tmp_path, partial(read_owner_file, notes))
    assert system == f"{PREAMBLE}\n\n{section('Cite sources.')}\n\n{PROMPT}"


async def test_a_missing_file_gives_no_instructions_section(tmp_path: Path) -> None:
    absent = partial(read_owner_file, tmp_path / "absent.md")
    assert await first_system_message(tmp_path, absent) == f"{PREAMBLE}\n\n{PROMPT}"


async def test_a_blank_file_gives_no_instructions_section(tmp_path: Path) -> None:
    blank = tmp_path / "Instructions.md"
    blank.write_text("  \n\n")
    system = await first_system_message(tmp_path, partial(read_owner_file, blank))
    assert system == f"{PREAMBLE}\n\n{PROMPT}"


async def test_each_spawn_reads_the_instructions_fresh(tmp_path: Path) -> None:
    notes = tmp_path / "Instructions.md"
    notes.write_text("Cite sources.")
    provider = FakeProvider([text_turn("one"), text_turn("two")])
    subagents = make_pool(tmp_path, provider, partial(read_owner_file, notes))
    try:
        await subagents.spawn("cli:a", "cli", RESEARCHER, "first")
        await until(lambda: len(provider.calls) == 1)
        notes.write_text("Quote exactly.")
        await subagents.spawn("cli:a", "cli", RESEARCHER, "second")
        await until(lambda: len(provider.calls) == 2)
    finally:
        await subagents.aclose()
    first, second = (call[0]["content"] for call in provider.calls)
    assert first == f"{PREAMBLE}\n\n{section('Cite sources.')}\n\n{PROMPT}"
    assert second == f"{PREAMBLE}\n\n{section('Quote exactly.')}\n\n{PROMPT}"


async def test_a_booted_subagent_gets_the_global_instructions_not_the_soul(
    tmp_path: Path, sock_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    instructions = tmp_path / "Instructions.md"
    instructions.write_text("GLOBAL-NOTE")
    soul = tmp_path / "Soul.md"
    soul.write_text("SOUL-NOTE")
    monkeypatch.setattr("chief.boot.peers.INSTRUCTIONS_PATH", instructions)
    monkeypatch.setattr("chief.agent.session.SOUL_PATH", soul)
    go = asyncio.Event()  # holds the result until the spawning turn has ended
    provider = FakeProvider([])
    provider.route(SUB_PROMPT, [text_turn("findings: 42")], hold=go)
    provider.route("from subagent", [text_turn("noted")])
    provider.route("SPAWN-IT", [spawn(), text_turn("spawned it")])
    async with daemon(tmp_path, sock_path, provider, **SPAWN_PASSES) as (
        app,
        _cli,
        ticks,
    ):
        await app.dispatcher.handle(owner("cli", "cli:a", "SPAWN-IT"))
        await until(lambda: sub_calls(provider) != [])
        await ticks.wait("cli:a", 1)
        go.set()
        await ticks.wait("cli:a", 2)
        assert pool(app).live() == []

    [first, *_] = sub_calls(provider)
    assert first[0]["content"] == (
        f"{PREAMBLE}\n\n{section('GLOBAL-NOTE')}\n\n{SUB_PROMPT}"
    )
    assert "SOUL-NOTE" not in json.dumps(sub_calls(provider))
    # Positive control: the parent does get its soul, so the patch took effect.
    assert "SOUL-NOTE" in json.dumps(parent_calls(provider, "SPAWN-IT")[0])


async def test_a_spawn_is_refused_while_a_restart_waits(tmp_path: Path) -> None:
    provider = FakeProvider([text_turn("done")])
    subagents = make_pool(tmp_path, provider, lambda: "", restarting=lambda: True)
    try:
        result = await subagents.spawn("cli:a", "cli", RESEARCHER, "dig in")
        assert result.startswith("error: a restart is waiting")
        assert "restart with now=true" in result
        assert subagents.live() == []
    finally:
        await subagents.aclose()
    assert provider.calls == []
