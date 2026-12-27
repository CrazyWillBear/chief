"""The ``squad`` tool's ``escalate``: a leader asks the owner about a held call.

Core allows ``squad`` with no card (``gate_rules``), so this raises the owner's
card for the member's own call.
"""

from chief.card_surface import CardSurface
from chief.squads.view import SquadView
from chief.tools import ToolContext


async def escalate(
    squads: SquadView,
    cards: CardSurface,
    context: ToolContext,
    card_id: int | None,
    note: str,
) -> str:
    """Ask the owner to approve a held call of a member the caller leads.

    Args:
        squads: Says who leads whom.
        cards: Holds the members' held calls and shows them to the owner.
        context: The calling session.
        card_id: The held call's number.
        note: What the owner should know; may be empty.

    Returns:
        What happened, or the refusal.
    """
    card = next((c for c in cards.approvals.open_cards() if c.id == card_id), None)
    # One answer for every miss, so it says nothing of another squad's calls.
    leaders = await squads.leaders()
    if card is None or leaders.get(card.thread_key) != context.thread_key:
        return f"error: no held call #{card_id} by a member of a squad you lead"
    if not await cards.escalate(card, note):
        return f"error: #{card_id} is no longer held; the owner was asked or it closed"
    return (
        f"asked the owner to approve #{card_id}; the member is told the result, "
        "so there is nothing to wait for."
    )
