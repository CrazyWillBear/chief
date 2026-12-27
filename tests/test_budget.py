"""Budget: cycle accounting, thresholds, session refusal/downgrade/notice."""

import asyncio
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncEngine

from chief.agent.manager import SessionManager
from chief.agent.turn_budget import BUDGET_STOP_TEXT
from chief.budget import Budget, BudgetState, BudgetStatus, SquadSpend
from chief.persistence.db import make_session_factory
from chief.persistence.models import SpendRow
from chief.persistence.store import MessageStore
from chief.provider.base import Completion, ProviderEvent, ToolCall, Usage
from chief.tools import ToolRegistry
from tests.fakes import FakeProvider


async def noop_delta(text: str) -> None:
    pass


def costed_turn(text: str, cost: float) -> list[ProviderEvent]:
    return [Completion(text=text, usage=Usage(cost=cost))]


def make_budget(engine: AsyncEngine, cap: float) -> Budget:
    return Budget(make_session_factory(engine), cap_usd=cap)


@pytest.mark.parametrize(
    ("cap", "spent", "state"),
    [
        (1.0, 0.0, BudgetState.OK),
        (1.0, 0.75, BudgetState.WARN),  # a threshold counts as crossed when met
        (1.0, 0.74, BudgetState.OK),
        (1.0, 0.99, BudgetState.WARN),
        (1.0, 1.0, BudgetState.EXHAUSTED),
        (0.0, 100.0, BudgetState.OK),  # no cap
    ],
)
async def test_status_at_each_threshold(
    engine: AsyncEngine, cap: float, spent: float, state: BudgetState
) -> None:
    budget = Budget(make_session_factory(engine), cap_usd=cap, warn_ratio=0.75)
    await budget.record("t", spent)
    assert await budget.status() == BudgetStatus(state, spent, cap)


async def test_only_this_calendar_months_spend_counts(engine: AsyncEngine) -> None:
    factory = make_session_factory(engine)
    month = datetime.now(UTC).replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    async with factory() as db:
        for when, cost in (
            (month - timedelta(microseconds=1), 50.0),
            (month, 0.25),
            (datetime.now(UTC), 0.5),
        ):
            db.add(SpendRow(thread_key="t", cost=cost, created_at=when))
        await db.commit()
    assert (await make_budget(engine, cap=1.0).status()).spent == 0.75


async def test_spend_on_every_thread_counts_and_outlives_a_restart(
    engine: AsyncEngine,
) -> None:
    budget = make_budget(engine, cap=1.0)
    await asyncio.gather(*(budget.record(f"t{n}", 0.25) for n in range(4)))
    await budget.record("t", -5.0)  # a provider's bad number never refunds
    assert (await make_budget(engine, cap=1.0).status()).state is BudgetState.EXHAUSTED


def make_manager(
    provider: FakeProvider,
    store: MessageStore,
    budget: Budget,
    downgrade: str | None = None,
) -> SessionManager:
    return SessionManager(
        provider=provider,
        tools_factory=lambda thread, channel: ToolRegistry(),
        store=store,
        default_model="big-model",
        system_prompt="s",
        max_concurrent=4,
        budget=budget,
        downgrade_model=downgrade,
    )


async def test_exhausted_without_downgrade_refuses_turn(
    engine: AsyncEngine, store: MessageStore
) -> None:
    budget = make_budget(engine, cap=1.0)
    await budget.record("t", 2.0)
    provider = FakeProvider([])
    manager = make_manager(provider, store, budget)
    session = await manager.get_or_create("cli:t", "cli")
    result = await session.run_turn("hi", noop_delta, sender="owner")
    assert "budget exhausted" in result.text
    assert provider.calls == []
    saved = await store.load("cli:t")
    assert saved[0] == {"role": "user", "content": "hi", "sender": "owner"}
    assert "budget exhausted" in str(saved[1]["content"])


async def test_exhausted_with_downgrade_switches_model(
    engine: AsyncEngine, store: MessageStore
) -> None:
    budget = make_budget(engine, cap=1.0)
    await budget.record("t", 2.0)
    call = ToolCall(id="c", name="look", arguments={})
    provider = FakeProvider(
        [
            [Completion(text="", tool_calls=(call,), usage=Usage(cost=0.01))],
            costed_turn("cheap reply", 0.01),
        ]
    )
    manager = make_manager(provider, store, budget, downgrade="small-model")
    session = await manager.get_or_create("cli:t", "cli")
    result = await session.run_turn("hi", noop_delta, sender="owner")
    # Already over the cap, so the mid-turn stop leaves the cheap turn to finish.
    assert (result.text, result.notice) == ("cheap reply", None)
    assert provider.models == ["small-model", "small-model"]


async def test_crossing_warn_threshold_sets_notice(
    engine: AsyncEngine, store: MessageStore
) -> None:
    budget = make_budget(engine, cap=1.0)
    provider = FakeProvider([costed_turn("pricey", 0.9)])
    manager = make_manager(provider, store, budget)
    session = await manager.get_or_create("cli:t", "cli")
    result = await session.run_turn("hi", noop_delta, sender="owner")
    assert result.notice is not None
    assert "warn" in result.notice


async def test_a_sampling_note_follows_the_budget_notice(
    engine: AsyncEngine, store: MessageStore
) -> None:
    budget = make_budget(engine, cap=1.0)
    note = "big-model doesn't take effort; turned it off in config.yaml"
    provider = FakeProvider(
        [[Completion(text="pricey", usage=Usage(cost=0.9), notes=(note,))]]
    )
    session = await make_manager(provider, store, budget).get_or_create("cli:t", "cli")
    result = await session.run_turn("hi", noop_delta, sender="owner")
    assert result.notice is not None
    warning, told = result.notice.split("\n")
    assert "warn" in warning
    assert told == note


async def test_turn_cost_is_recorded(engine: AsyncEngine, store: MessageStore) -> None:
    budget = make_budget(engine, cap=10.0)
    provider = FakeProvider([costed_turn("ok", 0.25)])
    manager = make_manager(provider, store, budget)
    session = await manager.get_or_create("cli:t", "cli")
    await session.run_turn("hi", noop_delta, sender="owner")
    assert (await budget.status()).spent == 0.25


async def test_a_turn_stops_calling_tools_once_it_spends_the_rest(
    engine: AsyncEngine, store: MessageStore
) -> None:
    def costed_call(n: int) -> list[ProviderEvent]:
        call = ToolCall(id=f"c{n}", name="look", arguments={"n": n})
        return [Completion(text="", tool_calls=(call,), usage=Usage(cost=0.6))]

    budget = make_budget(engine, cap=1.0)
    provider = FakeProvider([costed_call(1), costed_call(2), costed_call(3)])
    manager = make_manager(provider, store, budget)
    session = await manager.get_or_create("cli:t", "cli")
    result = await session.run_turn("hi", noop_delta, sender="owner")
    # $1.20 spent against $1.00 left: no third call.
    assert len(provider.calls) == 2
    assert result.text == BUDGET_STOP_TEXT  # never an empty reply
    assert result.notice is not None and "exhausted" in result.notice


async def count_rows(engine: AsyncEngine) -> int:
    async with make_session_factory(engine)() as db:
        return await db.scalar(select(func.count()).select_from(SpendRow)) or 0


async def test_a_squad_charge_is_tagged_and_summed_over_all_time(
    engine: AsyncEngine,
) -> None:
    budget = make_budget(engine, cap=0.0)
    await budget.record("web:a", 0.5, "1@x")
    await budget.record("web:b", 0.25, "1@x")
    await budget.record("web:c", 9.0, "2@y")
    assert await budget.squad_spend("1@x") == SquadSpend(0.75, uncosted=False)


async def test_a_zero_cost_squad_charge_is_kept_and_marks_uncosted(
    engine: AsyncEngine,
) -> None:
    budget = make_budget(engine, cap=0.0)
    await budget.record("web:a", 0.5, "1@x")
    await budget.record("web:a", 0.0, "1@x")
    assert await budget.squad_spend("1@x") == SquadSpend(0.5, uncosted=True)


async def test_a_zero_cost_charge_with_no_squad_is_dropped(
    engine: AsyncEngine,
) -> None:
    budget = make_budget(engine, cap=0.0)
    await budget.record("web:a", 0.0)
    assert await count_rows(engine) == 0


async def test_the_squad_callback_fires_after_a_costed_squad_charge_commits(
    engine: AsyncEngine,
) -> None:
    budget = make_budget(engine, cap=0.0)
    seen: list[tuple[str, float]] = []

    async def on_spend(squad: str) -> None:
        # The row is already committed, so the total includes this charge.
        seen.append((squad, (await budget.squad_spend(squad)).spent))

    budget.set_on_squad_spend(on_spend)
    await budget.record("web:a", 0.5, "1@x")
    await budget.record("web:a", 0.0, "1@x")
    await budget.record("web:a", 0.5)
    assert seen == [("1@x", 0.5)]


async def test_squad_charges_still_count_toward_the_monthly_status(
    engine: AsyncEngine,
) -> None:
    budget = make_budget(engine, cap=10.0)
    await budget.record("web:a", 0.5, "1@x")
    assert (await budget.status()).spent == 0.5
