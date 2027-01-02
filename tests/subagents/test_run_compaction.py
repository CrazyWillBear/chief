"""A subagent run shortens its own history, through the pool and ``run_turn``."""

import asyncio
import json
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy.ext.asyncio import AsyncEngine

from chief.agent.compaction import Compactor
from chief.agent.compaction_keep import TRIM_MARK
from chief.audit import AuditLog
from chief.budget import Budget
from chief.hooks.pretool import CURRENT_TURN
from chief.persistence.db import make_session_factory
from chief.provider.base import (
    NOTE_PREFIX,
    Completion,
    ProviderError,
    ToolCall,
    ToolSpec,
    Usage,
    is_note,
)
from chief.subagents import AgentDef
from chief.subagents.drive import RunDeps
from chief.subagents.pool import SubagentPool
from chief.subagents.run import SubagentRun
from chief.tools import Tool, ToolRegistry
from tests.agent.test_compaction import FixedWindow
from tests.fakes import FakeProvider, Turn

RUN = "sub:cli:a:abc123"
ASK = "WRITE-THE-NOTE"
TOO_LONG = ProviderError("HTTP 400: prompt is too long: 250000 tokens")
LIMIT = 3000
AGENT = AgentDef(
    name="researcher", description=".", system_prompt="Go.", tools=(), model=None
)


@pytest.fixture(autouse=True)
def _pinned_run_id(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("chief.subagents.pool.new_run_id", lambda parent: RUN)


def act(n: int, cost: float = 0) -> Turn:
    call = ToolCall(f"c{n}", "act", {"n": n})
    return [Completion(text="", tool_calls=(call,), usage=Usage(cost=cost))]


def said(text: str, cost: float = 0) -> Turn:
    return [Completion(text=text, usage=Usage(cost=cost))]


class Rig:
    """A pool whose one tool returns about a thousand tokens a call."""

    def __init__(
        self,
        tmp_path: Path,
        script: list[Turn],
        *,
        limit: int = LIMIT,
        own_limit: Callable[[str | None], int | float | None] | None = None,
        agent: AgentDef = AGENT,
        **deps: Any,
    ) -> None:
        prompt = tmp_path / "prompt.md"
        prompt.write_text(ASK)
        self.provider = FakeProvider(script)
        self.compactor = Compactor(
            self.provider,
            "m",
            FixedWindow(1_000_000),
            limit=limit,
            keep_recent=4,
            note_max_tokens=100,
            trim_tool_tokens=100,
            prompt_file=prompt,
        )
        self.ran: list[int] = []
        self.opened: list[str] = []  # what each call's turn started on
        self.on_act: Callable[[int], None] = lambda n: None
        self.reports: list[str] = []
        self.agent = agent

        async def run_act(n: int) -> str:
            turn = CURRENT_TURN.get()
            assert turn is not None
            self.opened.append(turn.messages[turn.start]["content"])
            self.ran.append(n)
            self.on_act(n)
            return f"result {n} " + "x" * 4000

        registry = ToolRegistry()
        registry.register(Tool(ToolSpec("act", "acts", {"type": "object"}), run_act))

        async def deliver(_message: Any, _channel: str, rendered: str) -> None:
            self.reports.append(rendered)

        self.pool = SubagentPool(
            RunDeps(
                self.provider,
                lambda: "m",
                asyncio.Semaphore(1),
                compactor=self.compactor,
                own_limit=own_limit or (lambda named: None),
                **deps,
            ),
            lambda *_: registry,
            deliver,
            AuditLog(tmp_path / "audit.jsonl"),
            60.0,
            lambda: "",
        )

    async def run(self) -> SubagentRun:
        await self.pool.spawn("cli:a", "cli", self.agent, "THE-TASK")
        return self.pool.listed("cli:a")[0]

    async def finished(self) -> SubagentRun:
        run = await self.run()
        await until(lambda: bool(self.reports))
        return run

    def notes(self) -> list[int]:
        """Which model calls were note requests."""
        return [
            i
            for i, call in enumerate(self.provider.calls)
            if ASK in str(call[-1]["content"])
        ]


async def until(predicate: Callable[[], bool]) -> None:
    async def loop() -> None:
        while not predicate():
            await asyncio.sleep(0.001)

    await asyncio.wait_for(loop(), timeout=5)


def paired(call: list[dict[str, Any]]) -> bool:
    asked = [c["id"] for m in call for c in m.get("tool_calls") or []]
    answered = [m["tool_call_id"] for m in call if m["role"] == "tool"]
    return asked == answered


def requests(call: list[dict[str, Any]]) -> list[str]:
    return [str(m["content"]) for m in call if m["role"] == "user"]


async def test_a_run_past_its_threshold_mid_turn_compacts_and_reports(
    tmp_path: Path,
) -> None:
    script = [act(1), act(2), act(3), said("the note"), said("findings")]
    rig = Rig(tmp_path, script)
    rig.on_act = lambda n: rig.pool.deliver(RUN, "PARENT-SAYS") if n == 1 else None

    await rig.finished()

    assert rig.notes() == [3]
    assert "findings" in rig.reports[0]
    sent = rig.provider.calls[-1]
    assert sent[0]["role"] == "system" and not is_note(sent[0])
    assert sent[1]["content"] == NOTE_PREFIX + "the note"
    before = requests(rig.provider.calls[2])
    assert requests(sent) == before
    assert "THE-TASK" in before[0] and "PARENT-SAYS" in before[1]
    assert paired(sent)
    assert rig.ran == [1, 2, 3]
    # The newest result is unread, so it is whole; the older kept one is trimmed.
    results = [m["content"] for m in sent if m["role"] == "tool"]
    assert TRIM_MARK in results[0] and TRIM_MARK not in results[-1]


async def test_a_tool_after_a_compaction_still_sees_where_its_turn_began(
    tmp_path: Path,
) -> None:
    script = [act(1), act(2), act(3), said("the note"), act(4), said("ok")]
    rig = Rig(tmp_path, script)

    await rig.finished()

    assert rig.notes()[0] == 3
    assert all("THE-TASK" in opened for opened in rig.opened)


@pytest.mark.parametrize("where", ["profile", "default"])
async def test_a_live_edit_of_the_threshold_reaches_a_running_run(
    tmp_path: Path, where: str
) -> None:
    limits: dict[str | None, int] = {}
    rig = Rig(
        tmp_path,
        [act(1), act(2), act(3), said("the note"), said("ok")],
        limit=900_000,
        own_limit=limits.get,
        agent=AgentDef(
            name="r", description=".", system_prompt="Go.", tools=(), model="Deep"
        ),
    )

    def edit(n: int) -> None:
        if n == 3 and where == "profile":
            limits["Deep"] = LIMIT
        elif n == 3:
            rig.compactor.default_limit = LIMIT

    rig.on_act = edit

    await rig.finished()

    assert rig.notes() == [3]


async def test_the_profile_limit_beats_the_default_one(tmp_path: Path) -> None:
    script = [act(1), act(2), act(3), said("ok")]
    rig = Rig(tmp_path, script, own_limit=lambda named: 900_000)

    await rig.finished()

    assert rig.notes() == []


async def test_a_refused_request_is_compacted_and_sent_once_more(
    tmp_path: Path,
) -> None:
    script = [act(1), act(2), act(3), TOO_LONG, said("the note"), said("ok")]
    rig = Rig(tmp_path, script, limit=900_000)

    await rig.finished()

    assert "ok" in rig.reports[0]
    refused, retried = rig.provider.calls[3], rig.provider.calls[5]
    assert is_note(retried[1]) and paired(retried)
    assert len(json.dumps(retried)) < len(json.dumps(refused))
    assert rig.ran == [1, 2, 3]


async def test_a_request_refused_twice_fails_the_run(tmp_path: Path) -> None:
    script = [act(1), act(2), act(3), TOO_LONG, said("the note"), TOO_LONG]
    rig = Rig(tmp_path, script, limit=900_000)

    run = await rig.finished()

    assert run.outcome == "failed"
    assert "prompt is too long" in rig.reports[0]
    assert len(rig.provider.calls) == 6


async def test_the_note_costs_the_run_the_budget_and_the_squad(
    tmp_path: Path, engine: AsyncEngine
) -> None:
    budget = Budget(make_session_factory(engine), cap_usd=0)

    async def charged_to(parent: str) -> str | None:
        return "1@site"

    script = [act(1), act(2), act(3), said("the note", cost=0.5), said("ok")]
    rig = Rig(tmp_path, script, budget=budget, charged_to=charged_to)

    run = await rig.finished()

    assert run.usage.cost == 0.5
    assert (await budget.status()).spent == 0.5
    assert (await budget.squad_spend("1@site")).spent == 0.5


async def test_a_note_that_spends_the_budget_ends_the_run_there(
    tmp_path: Path, engine: AsyncEngine
) -> None:
    budget = Budget(make_session_factory(engine), cap_usd=1.0)
    script = [act(1), act(2), act(3), said("the note", cost=2.0)]
    rig = Rig(tmp_path, script, budget=budget)

    run = await rig.finished()

    assert run.outcome == "budget"
    assert len(rig.provider.calls) == 4


async def test_a_cancel_during_the_note_call_ends_the_run(tmp_path: Path) -> None:
    rig = Rig(tmp_path, [act(1), act(2), act(3)])
    rig.provider.route(ASK, [said("the note")], hold=asyncio.Event())
    await rig.run()
    await until(lambda: rig.notes() != [])

    assert await rig.pool.cancel(RUN, "owner")

    assert "cancelled by owner" in rig.reports[0]
    assert len(rig.provider.calls) == 4


async def test_a_stop_during_the_note_call_makes_no_further_call(
    tmp_path: Path,
) -> None:
    stopped: list[str] = []

    async def is_stopped(parent: str) -> bool:
        return bool(stopped)

    hold = asyncio.Event()
    rig = Rig(tmp_path, [act(1), act(2), act(3)], stopped=is_stopped)
    rig.provider.route(ASK, [said("the note")], hold=hold)
    await rig.run()
    await until(lambda: rig.notes() != [])
    stopped.append("now")
    hold.set()
    await until(lambda: bool(rig.reports))

    assert "stopped with its squad" in rig.reports[0]
    assert len(rig.provider.calls) == 4


async def test_a_failed_compaction_leaves_the_history_whole_and_waits(
    tmp_path: Path,
) -> None:
    script = [act(1), act(2), act(3), ProviderError("HTTP 500"), act(4), said("ok")]
    rig = Rig(tmp_path, script)

    run = await rig.finished()

    assert run.outcome == "finished"
    # One note request, not one before every later call.
    assert rig.notes() == [3]
    assert len([m for m in rig.provider.calls[-1] if m["role"] == "tool"]) == 4


async def test_folding_the_last_thing_said_keeps_it_as_progress() -> None:
    run = SubagentRun(
        id=RUN,
        parent_key="cli:a",
        parent_channel="cli",
        agent=AGENT,
        task="dig",
        messages=[
            {"role": "system", "content": "s"},
            {"role": "assistant", "content": "looked at 3 of 5"},
        ],
    )

    run.adopt_history([{"role": "system", "content": NOTE_PREFIX + "n"}])

    assert run.progress() == "looked at 3 of 5"
    assert [m["role"] for m in run.messages] == ["system", "system"]

    run.messages.append({"role": "assistant", "content": "looked at 5 of 5"})
    run.adopt_history([{"role": "system", "content": NOTE_PREFIX + "n2"}])

    assert run.progress() == "looked at 5 of 5"
