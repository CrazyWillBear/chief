"""The ``squad`` native tool: a session's hand on the squad it leads or is in.

The owner's ``/squad`` command is the other way in. ``squad`` is housekeeping for
the gate, so every session may call it and the checks here are its only gate:
the caller must lead the squad for any change, and the risky steps (passing the
member limit, taking out the last member or a member at the limit, deleting)
raise the owner's cards here, which no approved list or hook skips.
"""

from collections.abc import Awaitable, Callable
from functools import partial

from chief.agent.manager import SessionManager
from chief.approvals import Approval
from chief.card_surface import CardSurface
from chief.gate_cards import AskApproval
from chief.persistence.squads import Squad
from chief.squads import cards
from chief.squads.report import member_report
from chief.squads.roster import find, key_in, made_by, squad_of
from chief.squads.seats import Deletion, Seat
from chief.squads.service import SquadService
from chief.squads.text import SquadError, SquadFullError, short_name, short_names
from chief.squads.tool import escalate
from chief.squads.tool_spec import SQUAD_SPEC
from chief.tools import Tool, ToolContext, ToolRegistry

# (sender, to, text) -> the router's reply: "sent <id> ..." or "error: ...".
Send = Callable[[str, str, str], Awaitable[str]]


class SquadTool:
    """Runs the ``squad`` tool's actions for the calling session."""

    def __init__(
        self,
        squads: SquadService,
        manager: SessionManager,
        send: Send,
        ask: AskApproval,
        cards: CardSurface,
        max_members: int,
        at_limit: Callable[[Squad], Awaitable[bool]],
    ) -> None:
        """Hold the services the actions use; ``max_members`` is the member limit."""
        self._squads = squads
        self._manager = manager
        self._send = send
        self._ask = ask
        self._cards = cards
        self._max_members = max_members
        self._at_limit = at_limit

    async def squad(
        self,
        context: ToolContext | None,
        action: str,
        name: str = "",
        session: str = "",
        message: str = "",
        lead_self: bool = False,
        model: str = "",
        effort: str = "",
        id: int | None = None,  # noqa: A002 - tool arg
        note: str = "",
    ) -> str:
        """Run one action; a refused one returns ``error: ...`` instead of raising.

        Args:
            context: The calling session.
            action: create, add, remove, delete, members or escalate.
            name: The squad's name, checked against the caller's own.
            session: The session an add or remove names.
            message: The first message a session created or added gets.
            lead_self: For create: make the caller the leader.
            model: The model for a session made here; empty for the default.
            effort: The reasoning effort for a session made here.
            id: For escalate: the held call's number.
            note: For escalate: what the owner should know.

        Returns:
            What happened, or the refusal.
        """
        if context is None:
            return "error: squad needs a session context"
        try:
            if action == "members":
                return await self._members(context, name)
            if action == "create":
                return await self._create(
                    context, name, message, lead_self, model or None, effort or None
                )
            if action == "add":
                return await self._add(
                    context, name, session, message, model or None, effort or None
                )
            if action == "remove":
                return await self._remove(context, name, session)
            if action == "delete":
                return await self._delete(context, name)
            if action == "escalate":
                return await escalate(self._squads, self._cards, context, id, note)
        except SquadError as exc:
            return f"error: {exc}"
        return (
            f"error: unknown action {action!r}; "
            "use create, add, remove, delete, members or escalate"
        )

    async def _create(
        self,
        context: ToolContext,
        name: str,
        message: str,
        lead_self: bool,
        model: str | None,
        effort: str | None,
    ) -> str:
        if (mine := squad_of(await self._squads.all(), context.thread_key)) is not None:
            raise SquadError(f"this session is already in squad {mine.name}")
        self._squads.check_leader(context.thread_key, context.channel)
        if lead_self:
            if message:
                raise SquadError("lead_self takes no message: you lead it yourself")
            made = await self._squads.create(
                name or None,
                context.thread_key,
                channel=context.channel,
                model=model,
                effort=effort,
            )
            return f"created squad {made.name}; you lead it"
        if not message:
            raise SquadError("create needs a message for the new leader")
        made = await self._squads.create(name or None, None, model=model, effort=effort)
        reply = await self._send(context.thread_key, made.leader, message)
        return f"created squad {made.name}, led by {short_name(made.leader)}; {reply}"

    async def _members(self, context: ToolContext, name: str) -> str:
        squad = await self._own(context, name)
        report = await member_report(squad, self._manager, self._cards.approvals)
        return f"squad {squad.name}:\n{report}"

    async def _add(
        self,
        context: ToolContext,
        name: str,
        session: str,
        message: str,
        model: str | None,
        effort: str | None,
    ) -> str:
        squad = await self._led(context, name, "add or remove sessions")
        if not session:
            raise SquadError("add needs a session")
        try:
            seat = await self._squads.add(
                squad.name,
                session,
                model=model,
                effort=effort,
                limit=self._max_members,
            )
        except SquadFullError as exc:
            question = partial(
                cards.add_question,
                squad,
                session,
                self._max_members,
                message,
                model,
                effort,
            )
            if not await self._approved(context, question):
                return (
                    f"not added: the owner did not approve going past the limit ({exc})"
                )
            await self._unchanged(context, squad)
            seat = await self._squads.add(
                squad.name, session, model=model, effort=effort
            )
        done = f"added {short_name(seat.thread_key)} to squad {squad.name}"
        return await self._introduce(context, seat, message, done)

    async def _remove(self, context: ToolContext, name: str, session: str) -> str:
        squad = await self._led(context, name, "add or remove sessions")
        if not session:
            raise SquadError("remove needs a session")
        key = key_in(squad, session)
        if key == squad.leader:
            raise SquadError("the leader can't be removed; use action=delete instead")
        question: Callable[[int], str] | None = None
        if list(squad.members) == [key]:
            question = partial(cards.remove_question, squad, key)
        elif await self._at_limit(squad):
            question = partial(cards.remove_at_limit_question, squad, key)
        if question is not None:
            if not await self._approved(context, question):
                return (
                    f"not removed: the owner did not approve removing "
                    f"{short_name(key)} from squad {squad.name}"
                )
            await self._unchanged(context, squad)
        if await self._squads.remove(squad.name, key):
            return (
                f"removed {short_name(key)}; squad {squad.name} had no members "
                "left, so it is deleted"
            )
        return f"removed {short_name(key)} from squad {squad.name}"

    async def _delete(self, context: ToolContext, name: str) -> str:
        squad = await self._led(context, name, "delete it")
        if not await self._approved(context, partial(cards.delete_question, squad)):
            return f"not deleted: squad {squad.name} is unchanged"
        made = [key for key in made_by(squad) if key != context.thread_key]
        sessions = False
        if made:
            question = partial(cards.sessions_question, squad, made)
            sessions = await self._approved(context, question)
        await self._unchanged(context, squad)
        deletion = await self._squads.delete(
            squad.name, sessions=sessions, keep=context.thread_key
        )
        return _deleted(squad, deletion)

    async def _introduce(
        self, context: ToolContext, seat: Seat, message: str, done: str
    ) -> str:
        if not message:
            return done
        reply = await self._send(context.thread_key, seat.thread_key, message)
        return f"{done}; {reply}"

    async def _own(self, context: ToolContext, name: str) -> Squad:
        """The caller's squad, in any role; ``name``, if given, must be it."""
        squads = await self._squads.all()
        if (mine := squad_of(squads, context.thread_key)) is None:
            raise SquadError("this session is not in a squad")
        if name and find(squads, name).id != mine.id:
            raise SquadError(f"this session is in squad {mine.name}, not {name}")
        return mine

    async def _led(self, context: ToolContext, name: str, verb: str) -> Squad:
        """The caller's squad, which the caller must lead to ``verb``."""
        squad = await self._own(context, name)
        if squad.leader != context.thread_key:
            raise SquadError(f"only the leader of squad {squad.name} can {verb}")
        return squad

    async def _approved(
        self, context: ToolContext, question: Callable[[int], str]
    ) -> bool:
        return await self._ask(context, question) is not Approval.DENY

    async def _unchanged(self, context: ToolContext, squad: Squad) -> None:
        """Refuse when the squad or the caller's place in it moved during a card."""
        if squad_of(await self._squads.all(), context.thread_key) != squad:
            raise SquadError(
                f"squad {squad.name} changed while the owner decided; "
                "nothing was changed"
            )


def _deleted(squad: Squad, deletion: Deletion) -> str:
    kept = [
        key for key in (squad.leader, *squad.members) if key not in deletion.sessions
    ]
    text = f"deleted squad {squad.name}"
    if deletion.sessions:
        text += f" and sessions {short_names(deletion.sessions)}"
    return f"{text}; kept {short_names(kept)}"


def register_squad_tool(
    registry: ToolRegistry,
    squads: SquadService,
    manager: SessionManager,
    *,
    send: Send,
    ask: AskApproval,
    cards: CardSurface,
    max_members: int,
    at_limit: Callable[[Squad], Awaitable[bool]],
) -> None:
    """Register the ``squad`` tool; the caller is the calling session.

    Args:
        registry: Tool registry to add the tool to.
        squads: The squad service the tool changes squads through.
        manager: Supplies each session's model and activity to ``members``.
        send: Delivers a message from the caller to another session.
        ask: The shared approval-card path for the risky steps.
        cards: Holds the cards open on each session, held calls among them.
        max_members: Most members a squad takes without the owner's approval.
        at_limit: Whether a squad's spend has reached its limit; then a member
            may leave only with the owner's approval.
    """
    tool = SquadTool(squads, manager, send, ask, cards, max_members, at_limit)
    registry.register(Tool(SQUAD_SPEC, tool.squad, wants_context=True))
