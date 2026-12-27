"""The ``squad`` tool's ``escalate`` and ``repo`` actions.

Core allows ``squad`` with no card (``gate_rules``), so ``escalate`` raises the
owner's card for the member's own call. ``repo`` needs none: git runs in the
shell's sandbox, and members gain only their own worktrees.
"""

from chief.card_surface import CardSurface
from chief.persistence.squads import Squad
from chief.squads.service import SquadService
from chief.squads.text import repo_text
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
    if card is None or not await squads.instructs(context.thread_key, card.thread_key):
        return f"error: no held call #{card_id} by a member of a squad you lead"
    if not await cards.escalate(card, note):
        return f"error: #{card_id} is no longer held; the owner was asked or it closed"
    return (
        f"asked the owner to approve #{card_id}; the member is told the result, "
        "so there is nothing to wait for."
    )


async def set_repo(squads: SquadService, squad: Squad, path: str, landing: str) -> str:
    """Set the repo of a squad the caller leads, or show it when nothing is given.

    Args:
        squads: Holds the rules.
        squad: The caller's squad.
        path: A folder in the repo; empty keeps the one it has.
        landing: How the squad's work lands; empty keeps the note it has.

    Returns:
        The repo, the note and each session's worktree.

    Raises:
        SquadError: If the repo can't be used.
    """
    if path or landing:
        squad = await squads.set_repo(squad.name, path or None, landing or None)
    return repo_text(squad)
