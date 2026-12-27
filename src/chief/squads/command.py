"""``/squad``: the owner's commands over the squad service, on every channel."""

import shlex
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, field

from chief.adapters.base import OWNER, Message
from chief.squads.seats import LEADER_CHANNELS
from chief.squads.service import SquadService
from chief.squads.stopping import SquadStops
from chief.squads.text import SquadError, short_name

# What a phone's keyboard makes of a typed ``"`` and ``--``.
_CURLY_QUOTES = str.maketrans("“”„", '"""')
_LONG_DASHES = ("—", "–")

_SEED = {"model": True, "effort": True}


@dataclass(frozen=True)
class Parsed:
    """A command's words, and its flags with their values."""

    words: list[str]
    values: dict[str, str] = field(default_factory=dict)
    switches: set[str] = field(default_factory=set)


@dataclass(frozen=True)
class _Verb:
    run: Callable[[Parsed, Message], Awaitable[str]]
    usage: str
    least: int  # how few words it takes
    most: int  # and how many
    flags: Mapping[str, bool] = field(default_factory=dict)


def _split(text: str) -> list[str]:
    """Split on spaces, honouring double quotes only: names hold apostrophes."""
    lexer = shlex.shlex(text.translate(_CURLY_QUOTES), posix=True)
    lexer.whitespace_split = True
    lexer.quotes = '"'
    lexer.escape = ""
    lexer.commenters = ""
    try:
        return list(lexer)
    except ValueError:
        raise SquadError("a quote is missing its other half") from None


def parse(text: str, flags: Mapping[str, bool]) -> Parsed:
    """Read a command's words and flags.

    Args:
        text: What follows the verb.
        flags: The valid flags, without dashes; True for one that takes a value.

    Returns:
        The words and flags.

    Raises:
        SquadError: On an unknown flag, a missing value or an open quote.
    """
    parsed = Parsed([])
    words = [
        "--" + word[1:] if word.startswith(_LONG_DASHES) else word
        for word in _split(text)
    ]
    while words:
        word = words.pop(0)
        if not word.startswith("--"):
            parsed.words.append(word)
            continue
        name, equals, value = word[2:].partition("=")
        if name not in flags:
            valid = ", ".join(f"--{flag}" for flag in flags)
            known = f"the valid ones are {valid}" if valid else "it takes no flags"
            raise SquadError(f"unknown flag --{name}: {known}")
        if not flags[name]:
            if equals:
                raise SquadError(f"--{name} takes no value")
            parsed.switches.add(name)
            continue
        if not equals and words and not words[0].startswith("--"):
            value = words.pop(0)
        if not value:
            raise SquadError(f"--{name} needs a value")
        parsed.values[name] = value
    return parsed


def _created(created: bool) -> str:
    return " (new session)" if created else ""


class SquadCommand:
    """Turns ``/squad ...`` into service calls and their results into replies."""

    def __init__(self, squads: SquadService, stops: SquadStops) -> None:
        """Bind the command to the service and the stops.

        Args:
            squads: Holds every rule; the command only parses and replies.
            stops: Stops and resumes a squad's members.
        """
        self._squads = squads
        self._stops = stops
        self._verbs = {
            "list": _Verb(self._list, "list", 0, 0),
            "new": _Verb(
                self._new,
                "new [name] [--leader <session>] [--model <m>] [--effort <e>]",
                0,
                1,
                {"leader": True, **_SEED},
            ),
            "add": _Verb(
                self._add,
                "add <squad> <session> [--model <m>] [--effort <e>]",
                2,
                2,
                _SEED,
            ),
            "remove": _Verb(self._remove, "remove <squad> <session>", 2, 2),
            "rename": _Verb(self._rename, "rename <squad> <new name>", 2, 2),
            "leader": _Verb(
                self._leader,
                "leader <squad> <session> [--model <m>] [--effort <e>]",
                2,
                2,
                _SEED,
            ),
            "delete": _Verb(
                self._delete,
                "delete <squad> [--sessions]",
                1,
                1,
                {"sessions": False},
            ),
            "stop": _Verb(self._stop, "stop [squad]", 0, 1),
            "resume": _Verb(self._resume, "resume [squad]", 0, 1),
        }

    async def handle(self, args: str, message: Message) -> str:
        """Run ``/squad <verb> ...``.

        Args:
            args: The argument text.
            message: The command message; ``new`` makes its thread the leader.

        Returns:
            The reply for the owner.
        """
        name, _, rest = args.partition(" ")
        verb = self._verbs.get(name)
        if verb is None:
            lines = [f"/squad {known.usage}" for known in self._verbs.values()]
            return "\n".join(
                [*lines, "a session that doesn't exist is created; quote spaced names"]
            )
        # A schedule's or another session's text can arrive as a command too.
        if message.sender != OWNER and name != "list":
            return "error: only the owner can change squads"
        try:
            parsed = parse(rest, verb.flags)
            if not verb.least <= len(parsed.words) <= verb.most:
                return f'usage: /squad {verb.usage} (put a name with spaces in "")'
            return await verb.run(parsed, message)
        except SquadError as error:
            return f"error: {error}"

    async def _list(self, parsed: Parsed, message: Message) -> str:
        lines = []
        for squad in await self._squads.all():
            members = ", ".join(map(short_name, squad.members)) or "none yet"
            leader = short_name(squad.leader)
            name = f"{squad.name} (stopped)" if squad.stopped else squad.name
            lines.append(f"{name}: led by {leader}; members: {members}")
        return "\n".join(lines) or "no squads"

    async def _new(self, parsed: Parsed, message: Message) -> str:
        name = parsed.words[0] if parsed.words else None
        model, effort = parsed.values.get("model"), parsed.values.get("effort")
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
        return (
            f"squad {squad.name} created, led by {short_name(squad.leader)}"
            f"{_created(squad.leader_made)}"
        )

    async def _add(self, parsed: Parsed, message: Message) -> str:
        squad, who = parsed.words
        seat = await self._squads.add(squad, who, **parsed.values)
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

    async def _rename(self, parsed: Parsed, message: Message) -> str:
        squad, name = parsed.words
        name = await self._squads.rename(squad, name)
        return f"squad {squad} is now called {name}"

    async def _leader(self, parsed: Parsed, message: Message) -> str:
        squad, who = parsed.words
        change = await self._squads.set_leader(squad, who, **parsed.values)
        new, old = short_name(change.seat.thread_key), short_name(change.old_leader)
        fate = "stays as a member" if change.old_leader_stays else "left the squad"
        new += _created(change.seat.created)
        return f"{new} now leads squad {squad}; {old} {fate}"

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
