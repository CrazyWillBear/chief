"""``/squad``: the owner's commands over the squad service, on every channel."""

import json
import math
from collections.abc import Awaitable, Callable

from chief.adapters.base import Message
from chief.squads.board import Board
from chief.squads.seats import LEADER_CHANNELS
from chief.squads.service import SquadService
from chief.squads.stopping import SquadStops
from chief.squads.text import CARD_WARNING, SquadError, short_name, spend_text
from chief.verbs import Parsed, Verb, run_verb

_SEED = {"model": True, "effort": True}


def _created(created: bool) -> str:
    return " (new session)" if created else ""


def _members(text: str) -> list[str]:
    """Split ``--members`` on commas, dropping blanks."""
    members = [who.strip() for who in text.split(",") if who.strip()]
    if not members:
        raise SquadError("--members needs a value")
    return members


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


class SquadCommand:
    """Turns ``/squad ...`` into service calls and their results into replies."""

    def __init__(
        self,
        squads: SquadService,
        covered: Callable[[str], Awaitable[bool]],
        board: Board,
        stops: SquadStops,
    ) -> None:
        """Bind the command to the service and the stops.

        Args:
            squads: Holds every rule; the command only parses and replies.
            covered: Tells whether a package decides a thread's calls in place of
                approval cards.
            board: Takes the owner's posts.
            stops: Stops and resumes a squad's members.
        """
        self._squads = squads
        self._board = board
        self._covered = covered
        self._stops = stops
        self._verbs = {
            "list": Verb(self._list, "list [--json]", 0, 0, {"json": False}),
            "new": Verb(
                self._new,
                "new [name] [--leader <session>] [--model <m>] [--effort <e>] "
                "[--members <a,b>]",
                0,
                1,
                {"leader": True, **_SEED, "members": True},
            ),
            "add": Verb(
                self._add,
                "add <squad> <session> [--model <m>] [--effort <e>]",
                2,
                2,
                _SEED,
            ),
            "remove": Verb(self._remove, "remove <squad> <session>", 2, 2),
            "rename": Verb(self._rename, "rename <squad> <new name>", 2, 2),
            "leader": Verb(
                self._leader,
                "leader <squad> <session> [--model <m>] [--effort <e>]",
                2,
                2,
                _SEED,
            ),
            "post": Verb(self._post, "post <squad> <text>", 2, 2, prose=True),
            "delete": Verb(
                self._delete,
                "delete <squad> [--sessions]",
                1,
                1,
                {"sessions": False},
            ),
            "stop": Verb(self._stop, "stop [squad]", 0, 1),
            "resume": Verb(self._resume, "resume [squad]", 0, 1),
            "limit": Verb(self._limit, "limit <squad> <usd|off>", 2, 2),
        }

    async def handle(self, args: str, message: Message) -> str:
        """Run ``/squad <verb> ...``.

        Args:
            args: The argument text.
            message: The command message; ``new`` makes its thread the leader.

        Returns:
            The reply for the owner.
        """
        return await run_verb(
            "squad",
            self._verbs,
            args,
            message,
            change="change squads",
            note="a session that doesn't exist is created; quote spaced names",
            refusals=(SquadError,),
        )

    async def _list(self, parsed: Parsed, message: Message) -> str:
        squads = await self._squads.all()
        spends = [await self._stops.spend(squad) for squad in squads]
        if "json" in parsed.switches:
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

    async def _new(self, parsed: Parsed, message: Message) -> str:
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
        squad = await self._squads.create(
            name, leader, channel=channel, model=model, effort=effort
        )
        seats = []
        try:
            for who in members:
                seats.append(await self._squads.add(squad.name, who))
        except SquadError:  # a bad member: undo the squad and the sessions it made
            await self._squads.delete(squad.name, sessions=True)
            raise
        reply = (
            f"squad {squad.name} created, led by {short_name(squad.leader)}"
            f"{_created(squad.leader_made)}"
        )
        if seats:
            joined = ", ".join(
                short_name(seat.thread_key) + _created(seat.created) for seat in seats
            )
            reply += f"; members: {joined}"
        if not await self._covered(squad.leader):
            reply += f"\n{CARD_WARNING}"
        return reply

    async def _add(self, parsed: Parsed, message: Message) -> str:
        squad, who = parsed.words
        model, effort = parsed.values.get("model"), parsed.values.get("effort")
        seat = await self._squads.add(squad, who, model=model, effort=effort)
        joined = f"{short_name(seat.thread_key)} joined squad {squad}"
        return joined + _created(seat.created)

    async def _remove(self, parsed: Parsed, message: Message) -> str:
        squad, who = parsed.words
        deleted = await self._squads.remove(squad, who)
        reply = f"{short_name(who)} left squad {squad}"
        if deleted:
            reply += "; it had no members left, so it is deleted"
        return reply

    async def _stop(self, parsed: Parsed, message: Message) -> str:
        name = parsed.words[0] if parsed.words else None
        squad, changed = await self._stops.stop(name, message.thread_key)
        if not changed:
            return f"squad {squad.name} is already stopped"
        return f"squad {squad.name} stopped; its members are held until /squad resume"

    async def _resume(self, parsed: Parsed, message: Message) -> str:
        name = parsed.words[0] if parsed.words else None
        squad, changed = await self._stops.resume(name, message.thread_key)
        if not changed:
            return f"squad {squad.name} is not stopped"
        return f"squad {squad.name} resumed"

    async def _limit(self, parsed: Parsed, message: Message) -> str:
        name, text = parsed.words
        limit = _limit_value(text)
        squad, held = await self._stops.set_limit(name, limit, message.thread_key)
        if limit is None:
            return f"squad {squad.name} has no spend limit"
        reply = f"squad {squad.name} limit set to ${limit:.2f}"
        if held:
            reply += "; its spend already reaches it, so it is stopped"
        return reply

    async def _rename(self, parsed: Parsed, message: Message) -> str:
        squad, name = parsed.words
        name = await self._squads.rename(squad, name)
        return f"squad {squad} is now called {name}"

    async def _leader(self, parsed: Parsed, message: Message) -> str:
        squad, who = parsed.words
        model, effort = parsed.values.get("model"), parsed.values.get("effort")
        change = await self._squads.set_leader(squad, who, model=model, effort=effort)
        new, old = short_name(change.seat.thread_key), short_name(change.old_leader)
        fate = "stays as a member" if change.old_leader_stays else "left the squad"
        new += _created(change.seat.created)
        return f"{new} now leads squad {squad}; {old} {fate}"

    async def _post(self, parsed: Parsed, message: Message) -> str:
        squad, text = parsed.words
        return await self._board.post_as_owner(squad, text)

    async def _delete(self, parsed: Parsed, message: Message) -> str:
        [squad] = parsed.words
        sessions = "sessions" in parsed.switches
        gone = await self._squads.delete(squad, sessions=sessions)
        if not sessions:
            return f"squad {squad} deleted; its sessions stay"
        names = ", ".join(map(short_name, gone.sessions)) or "none"
        reply = f"squad {squad} deleted, with the sessions made for it: {names}"
        if gone.kept:
            kept = ", ".join(map(short_name, gone.kept))
            reply += f"; could not delete {kept}, now busy or leading another squad"
        return reply
