"""Helpers for the ``squad`` tool's actions.

Core allows ``squad`` with no card (``gate_rules``), so ``escalate`` raises the
owner's card for a member's held call and ``proxy`` one for the change. ``repo``
needs none: git runs in the shell's sandbox, and members gain only their own
worktrees.
"""

from collections.abc import Awaitable, Callable
from functools import partial

from chief.card_surface import CardSurface
from chief.gate_cards import AskApproval
from chief.persistence.squads import Squad
from chief.squads import cards as squad_cards
from chief.squads.proxies import SquadProxies
from chief.squads.proxy_text import proxy_state
from chief.squads.roster import find, squad_of
from chief.squads.seats import Seat
from chief.squads.service import SquadService
from chief.squads.text import CARD_WARNING, SquadError, repo_text, short_name
from chief.squads.view import SquadView
from chief.tools import ToolContext

# (sender, to, text) -> the router's reply: "sent <id> ..." or "error: ...".
Send = Callable[[str, str, str], Awaitable[str]]


async def create_led(
    squads: SquadService,
    send: Send,
    context: ToolContext,
    name: str,
    message: str,
    model: str | None,
    effort: str | None,
    covered: Callable[[str], Awaitable[bool]],
) -> str:
    """Create a squad led by a new session, which reaches the owner through this one.

    Args:
        squads: Creates the squad.
        send: Delivers the brief to the new leader.
        context: The calling session.
        name: The squad's name; empty generates one.
        message: The new leader's brief.
        model: The new leader's model.
        effort: The new leader's reasoning effort.
        covered: Tells whether a package decides a thread's calls in place of
            approval cards.

    Returns:
        What was created, how it reaches the owner, how the brief went, and a
        warning for the owner if auto mode is off.

    Raises:
        SquadError: If the squad can't be created.
    """
    # Stored before the brief is sent, so the brief counts as an instruction.
    made = await squads.create(
        name or None,
        None,
        model=model,
        effort=effort,
        proxy=(context.thread_key, context.channel),
        origin=context.thread_key,
    )
    # A package starts a squad on its chat's setting when first asked about it:
    # ask now, before the owner can change that chat's.
    warning = card_note(await covered(made.leader))
    speaks = proxy_state(made.leader, await squads.proxy_of(made.leader))
    reply = await send(context.thread_key, made.leader, message)
    return (
        f"created squad {made.name}, led by {short_name(made.leader)}; "
        f"{speaks}; {reply}{warning}"
    )


def card_note(is_covered: bool) -> str:
    """End a created squad's result with the warning the caller owes the owner.

    Args:
        is_covered: Whether a package decides the squad's calls in place of
            approval cards; then there is nothing to say.
    """
    return "" if is_covered else f"\nTell the owner: {CARD_WARNING}"


async def introduce(
    send: Send, context: ToolContext, seat: Seat, message: str, done: str
) -> str:
    """Send a session that was just added its first message, if there is one.

    Args:
        send: Delivers it.
        context: The calling session.
        seat: The session added.
        message: What to send; empty for nothing.
        done: What to report before how the message went.

    Returns:
        The tool's reply.
    """
    if not message:
        return done
    reply = await send(context.thread_key, seat.thread_key, message)
    return f"{done}; {reply}"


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


async def removal_question(
    at_limit: Callable[[Squad], Awaitable[bool]], squad: Squad, key: str
) -> Callable[[int], str] | None:
    """Pick the card a member's removal raises, if it needs the owner's approval.

    Args:
        at_limit: Whether a squad's spend has reached its limit.
        squad: The squad the member leaves.
        key: The member's thread key.

    Returns:
        The card for the last member or for a squad at its limit, else None.
    """
    if list(squad.members) == [key]:
        return partial(squad_cards.remove_question, squad, key)
    if await at_limit(squad):
        return partial(squad_cards.remove_at_limit_question, squad, key)
    return None


async def remove_member(squads: SquadService, squad: Squad, key: str) -> str:
    """Take a member out of a squad the caller leads.

    Args:
        squads: The squad service.
        squad: The squad as read before the removal was decided on.
        key: The member's thread key.

    Returns:
        What happened, saying so when the squad went with its last member.

    Raises:
        SquadError: If the squad has changed since; nothing is changed then.
    """
    if await squads.remove(squad.name, key, squad):
        return (
            f"removed {short_name(key)}; squad {squad.name} had no members "
            "left, so it is deleted"
        )
    return f"removed {short_name(key)} from squad {squad.name}"
