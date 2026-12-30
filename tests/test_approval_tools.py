"""The ``withdraw_approval`` tool: chief takes back its own thread's cards."""

import json

from chief.approval_tools import (
    APPROVAL_RESULT,
    CardOutcomes,
    outcome_pair,
    register_approval_result_tool,
    register_withdraw_tool,
)
from chief.approvals import ApprovalBroker, Card, Settled
from chief.gate_held import held_still_pending
from chief.gate_outcomes import Outcome, card_still_pending
from chief.provider.base import ToolCall
from chief.provider.images import SENT_AT_KEY, SYNTHETIC_KEY
from chief.subagents import SubagentScope
from chief.tools import ToolContext, ToolRegistry


async def send(card: Card) -> None:
    pass


async def withdraw(registry: ToolRegistry, card_id: int, thread_key: str) -> str:
    call = ToolCall(id="1", name="withdraw_approval", arguments={"card_id": card_id})
    return await registry.dispatch(call, ToolContext(thread_key, "cli"))


async def test_withdraws_an_open_card_on_the_callers_thread() -> None:
    approvals = ApprovalBroker()
    registry = ToolRegistry()
    register_withdraw_tool(registry, approvals)
    card = await approvals.park("cli:t", lambda n: "ok?", send)

    result = await withdraw(registry, 1, "cli:t")

    assert result == "withdrew approval #1; it will not run."
    assert await card.future is Settled.WITHDRAWN


async def test_refuses_an_unknown_or_another_threads_card() -> None:
    approvals = ApprovalBroker()
    registry = ToolRegistry()
    register_withdraw_tool(registry, approvals)
    card = await approvals.park("cli:other", lambda n: "ok?", send)

    for card_id in (card.id, 99):
        result = await withdraw(registry, card_id, "cli:t")
        assert result == f"error: no pending approval #{card_id} in this thread"
    assert approvals.pending("cli:other") == [card]


async def ask(registry: ToolRegistry, card_id: int, thread_key: str = "cli:t") -> str:
    call = ToolCall(id="1", name=APPROVAL_RESULT, arguments={"card": card_id})
    return await registry.dispatch(call, ToolContext(thread_key, "cli"))


def _result_registry() -> tuple[ToolRegistry, ApprovalBroker, CardOutcomes]:
    approvals, outcomes, registry = ApprovalBroker(), CardOutcomes(), ToolRegistry()
    register_approval_result_tool(registry, approvals, outcomes)
    return registry, approvals, outcomes


def test_approval_result_is_a_read_only_tool() -> None:
    registry, _, _ = _result_registry()
    (spec,) = registry.specs()
    assert spec.read_only and spec.parameters["required"] == ["card"]


async def test_approval_result_answers_pending_recorded_and_unknown_cards() -> None:
    registry, approvals, outcomes = _result_registry()
    await approvals.park("cli:t", lambda n: "ok?", send)
    outcomes.record("cli:t", 7, "approved #7: gray {} returned:\nran")
    outcomes.record("cli:other", 8, "approved #8: secret")

    assert await ask(registry, 1) == card_still_pending(1)
    assert await ask(registry, 7) == "approved #7: gray {} returned:\nran"
    for card_id in (8, 99):
        assert await ask(registry, card_id) == (
            f"error: no approval #{card_id} in this thread"
        )


async def test_approval_result_needs_a_thread() -> None:
    registry, _, _ = _result_registry()
    call = ToolCall(id="1", name=APPROVAL_RESULT, arguments={"card": 1})
    assert await registry.dispatch(call) == (
        "error: approval_result is not available here"
    )


async def test_a_parked_card_waits_in_its_own_thread_until_it_settles() -> None:
    approvals, outcomes = ApprovalBroker(), CardOutcomes()
    first = await approvals.park("web:a", lambda n: "ok?", send)
    second = await approvals.park("web:b", lambda n: "ok?", send)
    third = await approvals.park("web:a", lambda n: "ok?", send)
    for card in (third, first, second):
        outcomes.parked(card)
    assert [c.id for c in outcomes.waiting("web:a")] == [1, 3]
    assert [c.id for c in outcomes.waiting("web:b")] == [2]
    assert outcomes.waiting("web:c") == []

    outcomes.record("web:a", 1, "approved #1: ok")
    outcomes.settled(3)
    outcomes.settled(3)  # settling twice is harmless
    assert outcomes.waiting("web:a") == []
    assert [c.id for c in outcomes.waiting("web:b")] == [2]


def test_outcome_pair_is_a_synthetic_call_and_its_result() -> None:
    asked, answer = outcome_pair(3, Outcome("approved", "approved #3: gray {}"))

    (call,) = asked["tool_calls"]
    assert asked["role"] == "assistant" and asked["content"] is None
    assert call["function"]["name"] == APPROVAL_RESULT
    assert json.loads(call["function"]["arguments"]) == {"card": 3}
    assert call["id"].startswith("approval_3_")
    assert asked[SYNTHETIC_KEY] == "approval #3 → approved"
    assert answer["role"] == "tool" and answer["tool_call_id"] == call["id"]
    assert answer["content"] == "approved #3: gray {}"
    assert (
        outcome_pair(3, Outcome("approved", "x"))[0]["tool_calls"][0]["id"]
        != (call["id"])
    )


def test_outcome_pair_says_when_an_approved_text_was_sent() -> None:
    _, sent = outcome_pair(3, Outcome("approved", "x", sent_at=12.5))
    _, other = outcome_pair(4, Outcome("approved", "x"))
    assert sent[SENT_AT_KEY] == 12.5
    assert SENT_AT_KEY not in other


async def test_a_card_shown_elsewhere_still_belongs_to_its_own_thread() -> None:
    registry, approvals, _ = _result_registry()
    card = await approvals.park("web:a", lambda n: "ok?", send)
    card.shown_in = "web:lead"

    assert await ask(registry, 1, "web:a") == card_still_pending(1)
    assert "no approval #1" in await ask(registry, 1, "web:lead")


async def test_a_held_call_reads_as_waiting_on_the_leader() -> None:
    registry, approvals, _ = _result_registry()
    card = await approvals.park("web:a", lambda n: "ok?", send)
    card.notice = "call: gray"
    assert await ask(registry, 1, "web:a") == held_still_pending(1)


async def test_a_subagent_reads_its_parent_threads_card_result() -> None:
    registry, approvals, outcomes = _result_registry()
    outcomes.record("cli:t", 7, "approved #7: ran")
    run = ToolContext("cli:t", "cli", subagent="sub:cli:t:abc")
    call = ToolCall(id="1", name=APPROVAL_RESULT, arguments={"card": 7})

    assert await SubagentScope(registry).dispatch(call, run) == "approved #7: ran"
