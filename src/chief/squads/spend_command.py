"""``/squad list`` and ``/squad limit``: what squads have spent, and their limits."""

import json
import math

from chief.persistence.squads import Squad
from chief.squads.stopping import SquadStops
from chief.squads.text import SquadError, short_name, spend_text


async def list_command(squads: list[Squad], stops: SquadStops, as_json: bool) -> str:
    """List each squad with its people and what it has spent.

    Args:
        squads: Every squad.
        stops: Totals each squad's spend.
        as_json: Whether to answer in JSON.

    Returns:
        The listing.
    """
    spends = [await stops.spend(squad) for squad in squads]
    if as_json:
        return json.dumps(
            [
                {
                    "name": s.name,
                    "leader": s.leader,
                    "members": list(s.members),
                    "spent": spend.spent,
                    "limit": s.limit_usd,
                    "uncosted": spend.uncosted,
                }
                for s, spend in zip(squads, spends, strict=True)
            ]
        )
    lines = []
    for squad, spend in zip(squads, spends, strict=True):
        members = ", ".join(map(short_name, squad.members)) or "none yet"
        leader = short_name(squad.leader)
        name = f"{squad.name} (stopped)" if squad.stopped else squad.name
        cost = spend_text(spend, squad.limit_usd)
        lines.append(f"squad {name}: led by {leader}; members: {members}; {cost}")
    return "\n".join(lines) or "no squads"


async def limit_command(
    stops: SquadStops, name: str, value: str, thread_key: str
) -> str:
    """Set or clear a squad's spend limit.

    Args:
        stops: Stores the limit and holds a squad that has reached it.
        name: The squad.
        value: Dollars above zero, or ``off``.
        thread_key: The thread asking.

    Returns:
        What the limit is now, and whether the squad was stopped.

    Raises:
        SquadError: On a bad value or an unknown squad.
    """
    limit = _limit_value(value)
    squad, held = await stops.set_limit(name, limit, thread_key)
    if limit is None:
        return f"squad {squad.name} has no spend limit"
    reply = f"squad {squad.name} limit set to ${limit:.2f}"
    if held:
        reply += "; its spend already reaches it, so it is stopped"
    return reply


def _limit_value(text: str) -> float | None:
    """Read a squad's limit in dollars; ``off`` means none."""
    if text == "off":
        return None
    try:
        value = float(text)
    except ValueError:
        value = math.nan
    if not 0 < value < math.inf:
        raise SquadError("the limit is dollars above zero, like 5 or 2.50, or off")
    return value
