"""``/squad new``: a squad, its leader and its first members in one go."""

import logging
from collections.abc import Awaitable, Callable, Mapping

from chief.adapters.base import Message
from chief.squads.proxy_text import direct_note
from chief.squads.seats import LEADER_CHANNELS, Seat
from chief.squads.service import SquadService
from chief.squads.text import CARD_WARNING, SquadError, short_name
from chief.verbs import Parsed

logger = logging.getLogger(__name__)


def created_note(created: bool) -> str:
    """Mark a session in a reply when it was created for the change.

    Args:
        created: Whether it was.
    """
    return " (new session)" if created else ""


def _members(text: str) -> list[str]:
    """Split ``--members`` on commas, dropping blanks."""
    members = [who.strip() for who in text.split(",") if who.strip()]
    if not members:
        raise SquadError("--members needs a value")
    return members


async def _undo(
    squads: SquadService, squad: str, seats: list[Seat], proxies: Mapping[str, str]
) -> None:
    """Delete a squad and the sessions it made; give its members' proxies back."""
    await squads.delete(squad, sessions=True)
    for seat in seats:
        if (proxy := proxies.get(seat.thread_key)) is None:
            continue
        try:
            await squads.set_proxy(seat.thread_key, proxy)
        except SquadError:
            logger.exception("could not give %s its proxy back", seat.thread_key)


async def new_command(
    squads: SquadService,
    covered: Callable[[str], Awaitable[bool]],
    parsed: Parsed,
    message: Message,
) -> str:
    """Create a squad and add its first members; a refused one undoes it all.

    Args:
        squads: The squad service.
        covered: Tells whether a package decides a thread's calls in place of
            approval cards.
        parsed: The command's words and flags.
        message: The command message; its thread leads unless one is named.

    Returns:
        The reply for the owner.

    Raises:
        SquadError: If the squad, its leader or a member is refused.
    """
    name = parsed.words[0] if parsed.words else None
    model, effort = parsed.values.get("model"), parsed.values.get("effort")
    members = _members(text) if (text := parsed.values.get("members")) else []
    channel = None
    if (leader := parsed.values.get("leader")) is None:
        if message.channel not in LEADER_CHANNELS:
            raise SquadError(
                "this chat can't lead a squad; name a leader with --leader"
            )
        leader, channel = message.thread_key, message.channel
    before = await squads.proxies()
    squad = await squads.create(
        name, leader, channel=channel, model=model, effort=effort
    )
    # Settles its auto mode now, as create_led does: adding members takes time.
    is_covered = await covered(squad.leader)
    seats: list[Seat] = []
    try:
        for who in members:
            seats.append(await squads.add(squad.name, who))
    except SquadError:
        await _undo(squads, squad.name, seats, before)
        raise
    reply = (
        f"squad {squad.name} created, led by {short_name(squad.leader)}"
        f"{created_note(squad.leader_made)}"
    )
    if seats:
        names = ", ".join(
            short_name(seat.thread_key) + created_note(seat.created) for seat in seats
        )
        reply += f"; members: {names}{direct_note(before, await squads.proxies())}"
    if not is_covered:
        reply += f"\n{CARD_WARNING}"
    return reply
