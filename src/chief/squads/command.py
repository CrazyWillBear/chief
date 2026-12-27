"""``/squad`` and ``/proxy``: the owner's commands over squads, on every channel."""

from collections.abc import Awaitable, Callable

from chief.adapters.base import OWNER, Message
from chief.squads.board import Board
from chief.squads.proxy_text import direct_note, proxy_state
from chief.squads.roster import find
from chief.squads.seats import LEADER_CHANNELS
from chief.squads.service import SquadService
from chief.squads.spend_command import limit_command, list_command
from chief.squads.stopping import SquadStops
from chief.squads.task_command import USAGE, tasks_command
from chief.squads.tasks import TaskBoard
from chief.squads.temporary import add_for_owner
from chief.squads.text import CARD_WARNING, SquadError, repo_text, short_name
from chief.verbs import Parsed, UsageError, Verb, run_verb, split_words

_SEED = {"model": True, "effort": True}
_PROXY_USAGE = "[on|off|<session>]"
_TASK_FLAGS = {
    "name": True,
    "desc": True,
    "assign": True,
    "after": True,
    "status": True,
    "result": True,
}


def _created(created: bool) -> str:
    return " (new session)" if created else ""


def _members(text: str) -> list[str]:
    """Split ``--members`` on commas, dropping blanks."""
    members = [who.strip() for who in text.split(",") if who.strip()]
    if not members:
        raise SquadError("--members needs a value")
    return members


class SquadCommand:
    """Turns ``/squad ...`` into service calls and their results into replies."""

    def __init__(
        self,
        squads: SquadService,
        covered: Callable[[str], Awaitable[bool]],
        board: Board,
        stops: SquadStops,
        tasks: TaskBoard,
    ) -> None:
        """Bind the command to the service and the stops.

        Args:
            squads: Holds every rule; the command only parses and replies.
            covered: Tells whether a package decides a thread's calls in place of
                approval cards.
            board: Takes the owner's posts.
            stops: Stops and resumes a squad's members.
            tasks: Makes and reads the owner's task changes.
        """
        self._squads = squads
        self._board = board
        self._task_board = tasks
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
                "add <squad> <session> [--model <m>] [--effort <e>] [--temporary] "
                "[--message <text>]",
                2,
                2,
                {**_SEED, "temporary": False, "message": True},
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
            "proxy": Verb(self._squad_proxy, f"proxy <squad> {_PROXY_USAGE}", 1, 2),
            "repo": Verb(
                self._repo,
                "repo <squad> [path] [--land <how work lands>]",
                1,
                2,
                {"land": True},
            ),
            "delete": Verb(
                self._delete,
                "delete <squad> [--sessions]",
                1,
                1,
                {"sessions": False},
            ),
            "stop": Verb(self._stop, "stop [squad]", 0, 1),
            "resume": Verb(self._resume, "resume [squad]", 0, 1),
            "tasks": Verb(self._tasks, USAGE, 1, 3, _TASK_FLAGS),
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

    async def proxy(self, args: str, message: Message) -> str:
        """Run ``/proxy``: show or change who speaks to the owner for a chat.

        Args:
            args: Nothing, ``on``, ``off`` or a session.
            message: The command message; its thread's setting is the one meant.

        Returns:
            The reply for the owner.
        """
        if message.sender != OWNER:
            return "error: only the owner can change a proxy"
        try:
            words = split_words(args)
            if any(word.startswith("--") for word in words):
                return "error: unknown flag: /proxy takes no flags"
            if len(words) > 1:
                return f'usage: /proxy {_PROXY_USAGE} (put a name with spaces in "")'
            return await self._proxy(message.thread_key, words, message.channel)
        except (SquadError, UsageError) as error:
            return f"error: {error}"

    async def _squad_proxy(self, parsed: Parsed, message: Message) -> str:
        squad, *through = parsed.words
        return await self._proxy(find(await self._squads.all(), squad).leader, through)

    async def _proxy(
        self, thread_key: str, through: list[str], channel: str | None = None
    ) -> str:
        if not through:
            return proxy_state(thread_key, await self._squads.proxy_of(thread_key))
        return proxy_state(
            *await self._squads.set_proxy(thread_key, through[0], channel)
        )

    async def _list(self, parsed: Parsed, message: Message) -> str:
        squads = await self._squads.all()
        return await list_command(squads, self._stops, "json" in parsed.switches)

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
        # Settles its auto mode now, as create_led does: adding members takes time.
        covered = await self._covered(squad.leader)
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
        if not covered:
            reply += f"\n{CARD_WARNING}"
        return reply

    async def _add(self, parsed: Parsed, message: Message) -> str:
        squad, who = parsed.words
        seat, note = await add_for_owner(
            self._squads,
            squad,
            who,
            model=parsed.values.get("model"),
            effort=parsed.values.get("effort"),
            temporary="temporary" in parsed.switches,
            message=parsed.values.get("message", ""),
        )
        name = short_name(seat.thread_key)
        return f"{name} joined squad {squad}{_created(seat.created)}{note}"

    async def _remove(self, parsed: Parsed, message: Message) -> str:
        squad, who = parsed.words
        found = find(await self._squads.all(), squad)
        deleted = await self._squads.remove(found, who)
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
        name, value = parsed.words
        return await limit_command(self._stops, name, value, message.thread_key)

    async def _rename(self, parsed: Parsed, message: Message) -> str:
        squad, name = parsed.words
        name = await self._squads.rename(squad, name)
        return f"squad {squad} is now called {name}"

    async def _leader(self, parsed: Parsed, message: Message) -> str:
        squad, who = parsed.words
        model, effort = parsed.values.get("model"), parsed.values.get("effort")
        before = await self._squads.proxies()
        change = await self._squads.set_leader(squad, who, model=model, effort=effort)
        new, old = short_name(change.seat.thread_key), short_name(change.old_leader)
        fate = "stays as a member" if change.old_leader_stays else "left the squad"
        new += _created(change.seat.created)
        note = direct_note(before, await self._squads.proxies())
        return f"{new} now leads squad {squad}; {old} {fate}{note}"

    async def _post(self, parsed: Parsed, message: Message) -> str:
        squad, text = parsed.words
        return await self._board.post_as_owner(squad, text)

    async def _repo(self, parsed: Parsed, message: Message) -> str:
        squad, *path = parsed.words
        landing = parsed.values.get("land")
        if not path and landing is None:
            return repo_text(find(await self._squads.all(), squad))
        where = path[0] if path else None
        return repo_text(await self._squads.set_repo(squad, where, landing))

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
