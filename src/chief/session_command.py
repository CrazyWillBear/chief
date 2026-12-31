"""``/session``: the owner's terminal verbs for web sessions, over the manager."""

import asyncio
import json
import logging
from collections.abc import Awaitable, Callable
from functools import partial
from typing import Protocol

from chief.adapters.base import OWNER, Message
from chief.agent.manager import SessionManager, VerifiedError
from chief.agent.restart_gate import TurnTicket
from chief.agent.seeding import create_seeded
from chief.agent.session_tools import busy_error, session_line
from chief.agent.squad_link import DeleteRefusedError
from chief.agent.wipe import UNGUARD_FIRST, ShieldedError
from chief.provider.model_names import UnknownModelError
from chief.schedule_text import ending_refusal
from chief.squads.seats import WEB_CHANNEL
from chief.squads.service import SquadService
from chief.squads.text import (
    WEB_PREFIX,
    SquadError,
    as_argument,
    clean_name,
    short_name,
)
from chief.verbs import Parsed, Verb, run_verb

logger = logging.getLogger(__name__)


class Turns(Protocol):
    """The dispatcher, as the command uses it: it runs one message as a turn."""

    def track(self, message: Message) -> TurnTicket:
        """Record ``message`` as held until its turn ends (see ``handle``)."""

    async def handle(
        self, message: Message, *, ticket: TurnTicket | None = None
    ) -> None:
        """Run the turn for ``message`` and send its reply."""


class SessionCommand:
    """Turns ``/session ...`` into manager calls and their results into replies."""

    def __init__(
        self,
        manager: SessionManager,
        squads: SquadService,
        turns: Turns,
        model_aliases: frozenset[str],
        resume_pair: Callable[[str, str], Awaitable[str]],
    ) -> None:
        """Bind the command to the sessions.

        Args:
            manager: Creates, lists and deletes the sessions.
            squads: Says which sessions belong to a squad.
            turns: Runs a ``--message`` as a turn in its new session.
            model_aliases: Model aliases a new session may use.
            resume_pair: Lifts the peer pause on two sessions' thread keys.
        """
        self._manager = manager
        self._squads = squads
        self._turns = turns
        self._aliases = model_aliases
        self._resume_pair = resume_pair
        self._turns_running: set[asyncio.Task[None]] = set()
        self._closed = False
        self._verbs = {
            "list": Verb(self._list, "list [--json]", 0, 0, {"json": False}),
            "new": Verb(
                self._new,
                "new <name> [--squad <s>] [--model <m>] "
                "[--effort <e>] [--message <text>]",
                1,
                1,
                {"squad": True, "model": True, "effort": True, "message": True},
            ),
            "delete": Verb(
                self._delete,
                "delete <name> [--end-schedules]",
                1,
                1,
                {"end-schedules": False},
            ),
            "guard": Verb(partial(self._shield, True), "guard <name>", 1, 1),
            "unguard": Verb(partial(self._shield, False), "unguard <name>", 1, 1),
            "verify": Verb(partial(self._verify, True), "verify <name>", 1, 1),
            "unverify": Verb(partial(self._verify, False), "unverify <name>", 1, 1),
            "resume": Verb(self._resume, "resume <a> <b>", 2, 2),
        }

    async def handle(self, args: str, message: Message) -> str:
        """Run ``/session <verb> ...``.

        Args:
            args: The argument text.
            message: The command message.

        Returns:
            The reply for the owner.
        """
        return await run_verb(
            "session",
            self._verbs,
            args,
            message,
            change="change sessions",
            note="quote spaced names",
            refusals=(SquadError, UnknownModelError, DeleteRefusedError, VerifiedError),
        )

    async def aclose(self) -> None:
        """Start no more turns (daemon shutdown).

        The running ones end through ``Dispatcher.aclose``, which stops them.
        """
        self._closed = True

    async def _list(self, parsed: Parsed, message: Message) -> str:
        rows = await self._manager.list_sessions()
        grouped = await self._squads.grouped()
        if "json" in parsed.switches:
            return json.dumps(
                [
                    {
                        "thread": r["thread"],
                        "channel": r["channel"],
                        "messages": r["count"],
                        "last": r["last"],
                        "squad": r["thread"] in grouped,
                        "guarded": r["shielded"],
                    }
                    for r in rows
                ]
            )
        if not rows:
            return "no sessions"
        return "\n".join(
            session_line(
                r,
                (" (in a squad)" if r["thread"] in grouped else "")
                + (" (guarded)" if r["shielded"] else ""),
            )
            for r in rows
        )

    async def _new(self, parsed: Parsed, message: Message) -> str:
        [name] = parsed.words
        thread = WEB_PREFIX + clean_name(short_name(name))
        if not await self._make(thread, parsed):
            return f"error: session '{short_name(thread)}' already exists"
        reply = f"session {short_name(thread)} created"
        if squad := parsed.values.get("squad"):
            reply += f" in squad {squad}"
        if text := parsed.values.get("message"):
            if squad:  # a squad's first message goes in as the owner's mail
                await self._squads.brief(thread, text)
                started = True
            else:
                started = self._start_turn(Message(WEB_CHANNEL, OWNER, thread, text))
            reply += (
                "; its reply will appear in its web chat"
                if started
                else "; its message will run after the restart"
            )
        return reply

    def _start_turn(self, message: Message) -> bool:
        """Run ``message`` as a turn in the background; False once shutting down.

        It is recorded before anything else, so a shutdown or a death leaves it
        for the next boot.
        """
        ticket = self._turns.track(message)
        if self._closed:
            return False
        task = asyncio.get_running_loop().create_task(self._run_turn(message, ticket))
        self._turns_running.add(task)
        task.add_done_callback(self._turns_running.discard)
        return True

    async def _run_turn(self, message: Message, ticket: TurnTicket) -> None:
        try:
            await self._turns.handle(message, ticket=ticket)
        except Exception:
            logger.exception("a /session --message turn failed")

    async def _make(self, thread: str, parsed: Parsed) -> bool:
        """Create the session, in the squad it names; False if the name is taken."""
        model, effort = parsed.values.get("model"), parsed.values.get("effort")
        if (squad := parsed.values.get("squad")) is None:
            return await create_seeded(
                self._manager,
                self._aliases,
                thread,
                WEB_CHANNEL,
                model=model,
                effort=effort,
            )
        if await self._manager.channel(thread) is not None:
            return False
        # ``add`` checks the squad and the model before it creates anything.
        await self._squads.add(squad, thread, model=model, effort=effort)
        return True

    async def _find(self, name: str) -> str:
        """Return the one session ``name`` means: its key, or a web bare name.

        Every verb that acts on a session looks it up here, so guarding and
        deleting can never reach different sessions.

        Raises:
            SquadError: No session, or two (``dup`` and ``web:dup``).
        """
        found = [
            thread
            for thread in (name, WEB_PREFIX + name)
            if await self._manager.channel(thread) is not None
        ]
        if not found:
            raise SquadError(f"no session called '{short_name(name)}'")
        if len(found) == 2:
            raise SquadError(
                f"'{name}' could mean {found[0]} or {found[1]}; "
                "name the one you mean by its full key"
            )
        return found[0]

    async def _resume(self, parsed: Parsed, message: Message) -> str:
        a, b = parsed.words
        return await self._resume_pair(await self._find(a), await self._find(b))

    async def _delete(self, parsed: Parsed, message: Message) -> str:
        [name] = parsed.words
        thread = await self._find(name)
        # Schedules end with their chat, so the owner must say so once they are named.
        ending = await self._manager.ending_note([thread])
        if ending and "end-schedules" not in parsed.switches:
            retry = f"/session delete {as_argument(short_name(thread))} --end-schedules"
            raise SquadError(ending_refusal(ending, retry))
        try:
            deleted = await self._manager.delete(thread)
        except ShieldedError:
            return f"error: {UNGUARD_FIRST}"
        if not deleted:
            return busy_error(thread)
        return f"session {short_name(thread)} deleted"

    async def _shield(self, shielded: bool, parsed: Parsed, message: Message) -> str:
        [name] = parsed.words
        thread = await self._find(name)
        if not await self._manager.set_shielded(thread, shielded):
            raise SquadError(f"no session called '{short_name(thread)}'")
        state = "guarded" if shielded else "not guarded"
        return f"session {short_name(thread)} is {state}"

    async def _verify(self, verified: bool, parsed: Parsed, message: Message) -> str:
        [name] = parsed.words
        thread = await self._find(name)
        if not await self._manager.set_verified(thread, verified):
            raise SquadError(f"no session called '{short_name(thread)}'")
        state = "verified" if verified else "not verified"
        return f"session {short_name(thread)} is {state}"
