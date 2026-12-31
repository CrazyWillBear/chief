"""``/squad`` and ``/proxy``: the owner's commands over squads, on every channel."""

from collections.abc import Awaitable, Callable

from chief.adapters.base import OWNER, Message
from chief.schedule_text import ending_refusal
from chief.squads.board import Board
from chief.squads.new_command import created_note, new_command
from chief.squads.proxy_text import direct_note, proxy_state
from chief.squads.roster import find, made_by
from chief.squads.service import SquadService
from chief.squads.spend_command import limit_command, list_command
from chief.squads.stopping import SquadStops
from chief.squads.task_command import USAGE, tasks_command
from chief.squads.tasks import TaskBoard
from chief.squads.temporary import add_for_owner
from chief.squads.text import (
    SquadError,
    as_argument,
    repo_text,
    short_name,
    skipped_note,
)
from chief.verbs import Parsed, UsageError, Verb, run_verb, split_words

_SEED = {"model": True, "effort": True}
_PROXY_USAGE = "[on|off|<session>]"
_TASK_FLAGS = {
    "name": True,
    "desc": True,
    "assign": True,
    "after": True,
    "status": True,
    "note": True,
}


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
                "delete <squad> [--sessions] [--end-schedules]",
                1,
                1,
                {"sessions": False, "end-schedules": False},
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
        return await new_command(self._squads, self._covered, parsed, message)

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
        return f"{name} joined squad {squad}{created_note(seat.created)}{note}"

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
        new += created_note(change.seat.created)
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
        if sessions and "end-schedules" not in parsed.switches:
            made = made_by(find(await self._squads.all(), squad))
            if ending := await self._squads.ending_note(made):
                retry = f"/squad delete {as_argument(squad)} --sessions --end-schedules"
                raise SquadError(ending_refusal(ending, retry))
        gone = await self._squads.delete(squad, sessions=sessions)
        if not sessions:
            return f"squad {squad} deleted; its sessions stay"
        names = ", ".join(map(short_name, gone.sessions)) or "none"
        reply = f"squad {squad} deleted, with the sessions made for it: {names}"
        if gone.kept:
            kept = ", ".join(map(short_name, gone.kept))
            reply += f"; could not delete {kept}, now busy or leading another squad"
        return reply + skipped_note(gone.shielded)
