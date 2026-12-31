"""The ``squad`` native tool: a session's hand on the squad it leads or is in.

The owner's ``/squad`` command is the other way in. ``squad`` is housekeeping for
the gate, so every session may call it and the checks here are its only gate:
the caller must lead the squad for any change, and the risky steps (passing the
member limit, adding a chat with other people in it or one the owner took out of auto
mode, taking out the last member or a member at the limit, deleting) raise the owner's
cards here, as does a proxy change by anyone; no approved list or hook skips them.
"""

from collections.abc import Awaitable, Callable
from dataclasses import replace
from functools import partial

from chief.agent.manager import SessionManager
from chief.approvals import Approval
from chief.card_surface import CardSurface
from chief.gate_cards import AskApproval
from chief.persistence.squads import Squad
from chief.squads import cards
from chief.squads.report import deletion_report, member_report
from chief.squads.roster import find, key_in, made_by, squad_of
from chief.squads.service import SquadService
from chief.squads.task_rules import seen_by, sees_only_own
from chief.squads.text import SquadError, short_name
from chief.squads.tool import (
    Send,
    card_note,
    create_led,
    escalate,
    removal_question,
    remove_member,
    set_repo,
    squad_proxy,
)
from chief.squads.tool_add import SquadAdder
from chief.squads.tool_spec import SQUAD_SPEC
from chief.tools import Tool, ToolContext, ToolRegistry

# A model that reaches for the task board through ``squad`` is pointed to its tool.
_TASK_HINT = "for the task board, use the squad_task tool"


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
        keeps_cards: Callable[[str], Awaitable[bool]],
        covered: Callable[[str], Awaitable[bool]],
    ) -> None:
        """Hold the services the actions use; ``max_members`` is the member limit."""
        self._squads = squads
        self._manager = manager
        self._send = send
        self._ask = ask
        self._cards = cards
        self.adder = SquadAdder(squads, send, ask, max_members, keeps_cards)
        self._at_limit = at_limit
        self._covered = covered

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
        proxy: str = "",
        path: str = "",
        landing: str = "",
        temporary: bool = False,
        keep_commands: bool = False,
        **task_args: object,
    ) -> str:
        """Run one action; a refused one returns ``error: ...`` instead of raising.

        Args:
            context: The calling session.
            action: create, add, remove, delete, members, escalate, proxy or repo.
            name: The squad's name; only proxy takes one that isn't the caller's.
            session: The session an add or remove names.
            message: The first message a session created or added gets.
            lead_self: For create: make the caller the leader.
            model: The model for a session made here; empty for the default.
            effort: The reasoning effort for a session made here.
            id: For escalate: the held call's number.
            note: For escalate: what the owner should know.
            proxy: For proxy: ``on``, ``off`` or a session; empty only reports.
            path: For repo: a folder in the git repo the squad works on.
            landing: For repo: how the squad's work lands.
            temporary: For add: the new session does one job, then finishes.
            keep_commands: For delete: the deleted sessions' commands keep running.
            task_args: Task-board arguments, which this tool does not take.

        Returns:
            What happened, or the refusal.
        """
        if context is None:
            return "error: squad needs a session context"
        if task_args:
            return f"error: squad takes no {', '.join(task_args)}; {_TASK_HINT}"
        made_with = (model or None, effort or None)
        try:
            if action == "members":
                return await self._members(context, name)
            if action == "create":
                return await self._create(context, name, message, lead_self, *made_with)
            if action == "add":
                squad = await self._led(context, name, "add or remove sessions")
                return await self.adder.add(
                    context, squad, session, message, temporary, *made_with
                )
            if action == "remove":
                return await self._remove(context, name, session)
            if action == "delete":
                return await self._delete(context, name, keep_commands is True)
            if action == "proxy":
                return await squad_proxy(self._squads, self._ask, context, name, proxy)
            if action == "escalate":
                return await escalate(self._squads, self._cards, context, id, note)
            if action == "repo":
                squad = await self._led(context, name, "set its repo")
                return await set_repo(self._squads, squad, path, landing)
        except SquadError as exc:
            return f"error: {exc}"
        return (
            f"error: unknown action {action!r}; "
            "use create, add, remove, delete, members, escalate, proxy or repo; "
            f"{_TASK_HINT}"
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
            raise SquadError(
                f"this session is already in squad {mine.name}; {_TASK_HINT}"
            )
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
                origin=context.thread_key,
            )
            # Settles its auto mode now, as create_led does: its leader may change.
            warning = card_note(await self._covered(made.leader))
            return f"created squad {made.name}; you lead it{warning}"
        if not message:
            raise SquadError("create needs a message for the new leader")
        return await create_led(
            self._squads,
            self._send,
            context,
            name,
            message,
            model,
            effort,
            self._covered,
        )

    async def _members(self, context: ToolContext, name: str) -> str:
        squad = await self._own(context, name)
        tasks = await self._squads.tasks(squad)
        if sees_only_own(squad, context.thread_key):
            board = {task.number: task for task in tasks}
            tasks = list(seen_by(squad, context.thread_key, board).values())
            squad = replace(squad, members={context.thread_key: False})
        report = await member_report(squad, self._manager, self._cards.approvals, tasks)
        return f"squad {squad.name}:\n{report}"

    async def _remove(self, context: ToolContext, name: str, session: str) -> str:
        squad = await self._led(context, name, "add or remove sessions")
        if not session:
            raise SquadError("remove needs a session")
        key = key_in(squad, session)
        if key == squad.leader:
            raise SquadError("the leader can't be removed; use action=delete instead")
        if (question := await removal_question(self._at_limit, squad, key)) is not None:
            if not await self._approved(
                context, question, "remove a session from a squad"
            ):
                return (
                    f"not removed: the owner did not approve removing "
                    f"{short_name(key)} from squad {squad.name}"
                )
        return await remove_member(self._squads, squad, key)

    async def _delete(
        self, context: ToolContext, name: str, keep_commands: bool
    ) -> str:
        squad = await self._led(context, name, "delete it")
        if not await self._approved(
            context, partial(cards.delete_question, squad), "delete a squad"
        ):
            return f"not deleted: squad {squad.name} is unchanged"
        made = [key for key in made_by(squad) if key != context.thread_key]
        shielded = [key for key in made if await self._manager.shielded(key)]
        made = [key for key in made if key not in shielded]
        sessions, shown = False, None
        if made:
            ending = await self._manager.ending_note(made, keep_commands=keep_commands)
            question = partial(cards.sessions_question, squad, made, ending.text)
            shown = ending.ids
            sessions = await self._approved(
                context, question, "delete sessions a squad made"
            )
        # The card names no guarded session, so one unguarded since stays too.
        deletion = await self._squads.delete(
            squad.name,
            sessions=sessions,
            keep=(context.thread_key, *shielded),
            approved=squad,
            keep_commands=keep_commands,
            shown=shown,
        )
        return deletion_report(squad, deletion, shielded)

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
        self, context: ToolContext, question: Callable[[int], str], call: str
    ) -> bool:
        return await self._ask(context, question, call) is not Approval.DENY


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
    keeps_cards: Callable[[str], Awaitable[bool]],
    covered: Callable[[str], Awaitable[bool]],
) -> SquadAdder:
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
        keeps_cards: Whether the owner took a thread out of auto mode; then it
            joins only with the owner's approval.
        covered: Whether a package decides a thread's calls in place of approval
            cards; asked of a new leader as its squad is made.

    Returns:
        What adds members, which holds the member limit.
    """
    tool = SquadTool(
        squads, manager, send, ask, cards, max_members, at_limit, keeps_cards, covered
    )
    registry.register(Tool(SQUAD_SPEC, tool.squad, wants_context=True))
    return tool.adder
