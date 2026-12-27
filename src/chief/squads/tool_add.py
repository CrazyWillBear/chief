"""The ``squad`` tool's ``add``: a session joins, and the owner's card it may need."""

from functools import partial

from chief.approvals import Approval
from chief.gate_cards import AskApproval
from chief.persistence.squads import Squad
from chief.squads import cards
from chief.squads.proxy_text import direct_note
from chief.squads.service import SquadService
from chief.squads.temporary import need_job
from chief.squads.text import SquadError, SquadFullError, short_name
from chief.squads.tool import Send, check_unchanged, introduce
from chief.tools import ToolContext


class SquadAdder:
    """Adds sessions to a squad for the agent that leads it."""

    def __init__(
        self, squads: SquadService, send: Send, ask: AskApproval, max_members: int
    ) -> None:
        """Hold the services an add uses.

        Args:
            squads: The squad service.
            send: Delivers a session's first message.
            ask: The shared approval-card path.
            max_members: Most members a squad takes without the owner's approval.
        """
        self._squads = squads
        self._send = send
        self._ask = ask
        self._max_members = max_members

    async def add(
        self,
        context: ToolContext,
        squad: Squad,
        session: str,
        message: str,
        temporary: bool,
        model: str | None,
        effort: str | None,
    ) -> str:
        """Add a session to a squad the caller leads, asking the owner if need be.

        Args:
            context: The calling session.
            squad: The caller's squad.
            session: The session's name or thread key; a new name makes one.
            message: Its first message; may be empty.
            temporary: Whether it does one job, then finishes.
            model: A new session's model.
            effort: A new session's reasoning effort.

        Returns:
            What happened, or that the owner did not approve.

        Raises:
            SquadError: If the session can't join.
        """
        if not session:
            raise SquadError("add needs a session")
        need_job(temporary, message)
        add = partial(
            self._squads.add,
            squad.name,
            session,
            model=model,
            effort=effort,
            temporary=temporary,
        )
        before = await self._squads.proxies()
        try:
            seat = await add(limit=self._max_members)
        except SquadFullError as exc:
            question = partial(
                cards.add_question,
                squad,
                session,
                self._max_members,
                message,
                model,
                effort,
                temporary,
            )
            if await self._ask(context, question) is Approval.DENY:
                return (
                    f"not added: the owner did not approve going past the limit ({exc})"
                )
            await check_unchanged(self._squads, context, squad)
            seat = await add()
        done = f"added {short_name(seat.thread_key)} to squad {squad.name}"
        done += direct_note(before, await self._squads.proxies())
        return await introduce(self._send, context, seat, message, done)
