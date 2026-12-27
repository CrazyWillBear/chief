"""Budget: cycle accounting, thresholds, session refusal/downgrade/notice."""

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncEngine

from chief.agent.manager import SessionManager
from chief.agent.turn_budget import BUDGET_STOP_TEXT
from chief.budget import Budget, BudgetState, SquadSpend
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


async def test_status_transitions_ok_warn_exhausted(engine: AsyncEngine) -> None:
    budget = make_budget(engine, cap=1.0)
    assert (await budget.status()).state is BudgetState.OK
    await budget.record("t", 0.85)
    assert (await budget.status()).state is BudgetState.WARN
    await budget.record("t", 0.2)
    status = await budget.status()
    assert status.state is BudgetState.EXHAUSTED
    assert status.spent == 1.05


async def test_zero_cap_means_unlimited(engine: AsyncEngine) -> None:
    budget = make_budget(engine, cap=0.0)
    await budget.record("t", 100.0)
    assert (await budget.status()).state is BudgetState.OK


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
    provider = FakeProvider([costed_turn("cheap reply", 0.001)])
    manager = make_manager(provider, store, budget, downgrade="small-model")
    session = await manager.get_or_create("cli:t", "cli")
    result = await session.run_turn("hi", noop_delta, sender="owner")
    assert result.text == "cheap reply"
    assert len(provider.calls) == 1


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
