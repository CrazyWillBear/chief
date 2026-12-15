"""The ``withdraw_approval`` tool: chief takes back its own thread's cards."""

from chief.approval_tools import register_withdraw_tool
from chief.approvals import ApprovalBroker, Card, Settled
from chief.provider.base import ToolCall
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
