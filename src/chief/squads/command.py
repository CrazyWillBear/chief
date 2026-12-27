"""``/squad``: the owner's commands over the squad service, on every channel."""

import re
import shlex
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, field

from chief.adapters.base import OWNER, Message
from chief.squads.board import Board
from chief.squads.seats import LEADER_CHANNELS
from chief.squads.service import SquadService
from chief.squads.task_command import USAGE, tasks_command
from chief.squads.tasks import TaskBoard
from chief.squads.text import CARD_WARNING, SquadError, short_name

# What a phone's keyboard makes of a typed ``"`` and ``--``.
_CURLY_QUOTES = str.maketrans("“”„", '"""')
_LONG_DASHES = ("—", "–")
_NAME_THEN_TEXT = re.compile(r'\s*(?:["“”„]([^"“”„]+)["“”„]|(\S+))\s+(\S.*)', re.DOTALL)

_SEED = {"model": True, "effort": True}
_TASK_FLAGS = {
    "name": True,
    "desc": True,
    "assign": True,
    "after": True,
    "status": True,
    "result": True,
}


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
    prose: bool = False  # a squad's name, then text kept as typed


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


def _parse_prose(text: str) -> Parsed:
    """Read a squad's name, quoted if it has spaces, then the rest as typed."""
    match = _NAME_THEN_TEXT.match(text)
    if match is None:
        return Parsed([])
    quoted, bare, prose = match.groups()
    return Parsed([quoted or bare, prose])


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

    def __init__(
        self,
        squads: SquadService,
        covered: Callable[[str], Awaitable[bool]],
        board: Board,
        tasks: TaskBoard,
    ) -> None:
        """Bind the command to the service.

        Args:
            squads: Holds every rule; the command only parses and replies.
            covered: Tells whether a package decides a thread's calls in place of
                approval cards.
            board: Takes the owner's posts.
            tasks: Makes and reads the owner's task changes.
        """
        self._squads = squads
        self._board = board
        self._task_board = tasks
        self._covered = covered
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
            "post": _Verb(self._post, "post <squad> <text>", 2, 2, prose=True),
            "delete": _Verb(
                self._delete,
                "delete <squad> [--sessions]",
                1,
                1,
                {"sessions": False},
            ),
            "tasks": _Verb(self._tasks, USAGE, 1, 3, _TASK_FLAGS),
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
            parsed = _parse_prose(rest) if verb.prose else parse(rest, verb.flags)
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
            lines.append(f"{squad.name}: led by {leader}; members: {members}")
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
        reply = (
            f"squad {squad.name} created, led by {short_name(squad.leader)}"
            f"{_created(squad.leader_made)}"
        )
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

    async def _tasks(self, parsed: Parsed, message: Message) -> str:
        return await tasks_command(self._task_board, parsed.words, parsed.values)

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
