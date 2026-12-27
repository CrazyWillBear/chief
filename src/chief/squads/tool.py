"""The ``squad`` tool's ``escalate`` and ``proxy``, which ask the owner.

Core allows ``squad`` with no card (``gate_rules``), so these raise their own:
``escalate`` the one for a member's held call, ``proxy`` one for the change.
"""

from chief.card_surface import CardSurface
from chief.gate_cards import AskApproval
from chief.squads.proxies import SquadProxies
from chief.squads.roster import find, squad_of
from chief.squads.text import SquadError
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


async def squad_proxy(
    squads: SquadProxies,
    ask: AskApproval,
    context: ToolContext,
    name: str,
    proxy: str,
) -> str:
    """Show or change who speaks to the owner for a squad's leader.

    Args:
        squads: Holds the squads and their leaders' proxies.
        ask: The approval-card path a change takes.
        context: The calling session.
        name: The squad's name; empty for the caller's own.
        proxy: ``on``, ``off`` or a session; empty only reports.

    Returns:
        How the leader reaches the owner now, or that the owner refused.

    Raises:
        SquadError: If there is no such squad, or the change can't be made.
    """
    known = await squads.all()
    squad = find(known, name) if name else squad_of(known, context.thread_key)
    if squad is None:
        raise SquadError("this session is not in a squad")
    return await squads.ask_proxy(ask, context, squad.leader, proxy)
