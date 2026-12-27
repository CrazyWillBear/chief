"""The ``squad`` native tool: what a squad's leader can do about its members.

Core allows it with no card (``gate_rules``), so an action that needs the owner
must raise its own.
"""

from chief.card_surface import CardSurface
from chief.provider.base import ToolSpec
from chief.squads.view import SquadView
from chief.tools import Tool, ToolContext, ToolRegistry

_SPEC = ToolSpec(
    name="squad",
    description=(
        "Direct the squad you lead. action=escalate asks the owner to approve a "
        "member's held call: `id` is the N in the #N you were told about, and "
        "`note` is what the owner should know. The owner sees the exact call; if "
        "they approve, it runs as the member made it and the member is told the "
        "result. Only a squad's leader can escalate, and only the owner approves."
    ),
    parameters={
        "type": "object",
        "properties": {
            "action": {"type": "string", "enum": ["escalate"]},
            "id": {"type": "integer", "description": "escalate: the N in #N"},
            "note": {"type": "string", "description": "escalate: for the owner"},
        },
        "required": ["action"],
    },
)


def register_squad_tool(
    registry: ToolRegistry, squads: SquadView, cards: CardSurface
) -> None:
    """Register the ``squad`` tool; the caller is the calling session.

    Args:
        registry: Tool registry to add the tool to.
        squads: Says who leads whom.
        cards: Holds the members' held calls and shows them to the owner.
    """

    async def squad(
        context: ToolContext | None,
        action: str,
        id: int | None = None,  # noqa: A002 - tool arg
        note: str = "",
    ) -> str:
        if context is None:
            return "error: squad needs a session context"
        if action != "escalate":
            return f"error: unknown action '{action}' (escalate)"
        card = next((c for c in cards.approvals.open_cards() if c.id == id), None)
        # One answer for every miss, so it says nothing of another squad's calls.
        if card is None or not await squads.instructs(
            context.thread_key, card.thread_key
        ):
            return f"error: no held call #{id} by a member of a squad you lead"
        if not await cards.escalate(card, note):
            return f"error: #{id} is no longer held; the owner was asked or it closed"
        return (
            f"asked the owner to approve #{id}; the member is told the result, "
            "so there is nothing to wait for."
        )

    registry.register(Tool(_SPEC, squad, wants_context=True))
