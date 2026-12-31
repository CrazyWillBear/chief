"""Temporary members: what the owner's and the agent's ways to add one share."""

from chief.squads.instructions import has_instructions
from chief.squads.proxy_text import direct_note
from chief.squads.roster import squad_for
from chief.squads.seats import Seat
from chief.squads.service import SquadService
from chief.squads.text import SHARES_INSTRUCTIONS, SquadError


def need_job(temporary: bool, message: str) -> None:
    """Refuse a temporary session that would have nothing to do.

    Args:
        temporary: Whether the session is to be temporary.
        message: The first message it is to get.

    Raises:
        SquadError: If it is temporary and the message is blank.
    """
    if temporary and not message.strip():
        raise SquadError("a temporary session needs a first message: its job")


async def add_for_owner(
    squads: SquadService,
    squad: str,
    who: str,
    *,
    model: str | None,
    effort: str | None,
    temporary: bool,
    message: str,
) -> tuple[Seat, str]:
    """Add a session to a squad for the owner, and start it on a first message.

    Args:
        squads: The squad service.
        squad: The squad's name.
        who: The session's name or thread key.
        model: A created session's model.
        effort: A created session's reasoning effort.
        temporary: Whether it does one job, then finishes.
        message: Its first message; empty for none.

    Returns:
        The session, and a note when it lost its proxy by joining or when the people
        in its chat could now learn the squad's Instructions.md, else "".

    Raises:
        SquadError: If it can't join, or is temporary without a message.
    """
    need_job(temporary, message)
    before = await squads.proxies()
    seat = await squads.add(squad, who, model=model, effort=effort, temporary=temporary)
    note = direct_note(before, await squads.proxies())
    if await squads.outside(seat.thread_key):
        joined = squad_for(await squads.all(), seat.thread_key)
        if has_instructions(joined.key):
            note += f"; {SHARES_INSTRUCTIONS}"
    if message.strip():
        await squads.brief(seat.thread_key, message)
    return seat, note
