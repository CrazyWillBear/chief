"""``/session``: the owner's terminal verbs for web sessions, over the manager."""

import json
from typing import Protocol

from chief.adapters.base import OWNER, Message
from chief.agent.manager import SessionManager
from chief.agent.seeding import create_seeded
from chief.agent.session_tools import busy_error, session_line
from chief.agent.squad_link import DeleteRefusedError
from chief.persistence.session_files import deletable
from chief.provider.model_names import UnknownModelError
from chief.squads.seats import WEB_CHANNEL
from chief.squads.service import SquadService
from chief.squads.text import WEB_PREFIX, SquadError, clean_name, short_name
from chief.verbs import Parsed, Verb, run_verb


class Turns(Protocol):
    """The dispatcher, as the command uses it: it runs one message as a turn."""

    async def handle(self, message: Message, *, fire_restart: bool = True) -> None:
        """Run the turn for ``message`` and send its reply.

        ``fire_restart=False`` leaves a restart the turn asks for to the caller.
        """


class SessionCommand:
    """Turns ``/session ...`` into manager calls and their results into replies."""

    def __init__(
        self,
        manager: SessionManager,
        squads: SquadService,
        turns: Turns,
        model_aliases: frozenset[str],
    ) -> None:
        """Bind the command to the sessions.

        Args:
            manager: Creates, lists and deletes the sessions.
            squads: Says which sessions belong to a squad.
            turns: Runs a ``--message`` as a turn in its new session.
            model_aliases: Model aliases a new session may use.
        """
        self._manager = manager
        self._squads = squads
        self._turns = turns
        self._aliases = model_aliases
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
            "delete": Verb(self._delete, "delete <name>", 1, 1),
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
            refusals=(SquadError, UnknownModelError, DeleteRefusedError),
        )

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
                    }
                    for r in rows
                ]
            )
        if not rows:
            return "no sessions"
        return "\n".join(
            session_line(r, " (in a squad)" if r["thread"] in grouped else "")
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
            await self._turns.handle(
                Message(WEB_CHANNEL, OWNER, thread, text), fire_restart=False
            )
            reply += "; its reply is in its web chat"
        return reply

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

    async def _delete(self, parsed: Parsed, message: Message) -> str:
        [name] = parsed.words
        thread = WEB_PREFIX + short_name(name)
        if not deletable(thread):
            return "error: this chat can't be deleted"
        if await self._manager.channel(thread) is None:
            return f"error: no session called '{short_name(thread)}'"
        if not await self._manager.delete(thread):
            return busy_error(thread)
        return f"session {short_name(thread)} deleted"
