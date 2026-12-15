"""The ``withdraw_approval`` tool: chief takes back a call it no longer wants."""

from chief.approvals import ApprovalBroker
from chief.provider.base import ToolSpec
from chief.tools import Tool, ToolContext, ToolRegistry

_SPEC = ToolSpec(
    name="withdraw_approval",
    description=(
        "Withdraw a tool call of this thread that is still waiting for owner "
        "approval, so it never runs. Use the number from 'waiting for owner "
        "approval (#N)'."
    ),
    parameters={
        "type": "object",
        "properties": {
            "card_id": {"type": "integer", "description": "The N in #N."},
        },
        "required": ["card_id"],
    },
)


def register_withdraw_tool(registry: ToolRegistry, approvals: ApprovalBroker) -> None:
    """Register ``withdraw_approval``.

    Args:
        registry: The registry to add the tool to.
        approvals: Broker holding the open cards.
    """

    # A subagent's context carries its parent's thread, so it withdraws there.
    async def withdraw_approval(card_id: int, context: ToolContext) -> str:
        if not approvals.withdraw(card_id, context.thread_key):
            return f"error: no pending approval #{card_id} in this thread"
        return f"withdrew approval #{card_id}; it will not run."

    registry.register(Tool(_SPEC, withdraw_approval, wants_context=True))
