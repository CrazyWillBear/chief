"""The ``squad`` tool's ``add``: a session joins, and the owner's card it may need."""

from collections.abc import Awaitable, Callable, Collection
from functools import partial

from chief.approvals import Approval
from chief.gate_cards import AskApproval
from chief.persistence.squads import Squad
from chief.squads import cards
from chief.squads.instructions import has_instructions
from chief.squads.proxy_text import direct_note
from chief.squads.service import SquadService
from chief.squads.temporary import need_job
from chief.squads.text import (
    NeedsOwnerError,
    OutsideError,
    SquadError,
    SquadFullError,
    WiderError,
    short_name,
)
from chief.squads.tool import Send, introduce
from chief.tools import ToolContext


class SquadAdder:
    """Adds sessions to a squad for the agent that leads it."""

    def __init__(
        self,
        squads: SquadService,
        send: Send,
        ask: AskApproval,
        max_members: int,
        keeps_cards: Callable[[str], Awaitable[bool]],
    ) -> None:
        """Hold the services an add uses.

        Args:
            squads: The squad service.
            send: Delivers a session's first message.
            ask: The shared approval-card path.
            max_members: Most members a squad takes without the owner's approval.
            keeps_cards: Whether the owner took a thread out of auto mode; then it
                joins only with the owner's approval.
        """
        self._squads = squads
        self._send = send
        self._ask = ask
        self._max_members = max_members
        self._keeps_cards = keeps_cards

    def set_max_members(self, max_members: int) -> None:
        """Change the most members a squad takes without the owner's approval.

        Args:
            max_members: The limit.
        """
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
            model=model,
            effort=effort,
            temporary=temporary,
            origin=context.thread_key,
        )
        before = await self._squads.proxies()
        # Each card the owner approves lifts its own check for the next try.
        who, approved = session, None
        limit: int | None = self._max_members
        ask_first: Callable[[str], Awaitable[bool]] | None = self._keeps_cards
        wider: Collection[str] = ()
        while True:
            try:
                seat = await add(
                    squad.name,
                    who,
                    limit=limit,
                    ask_first=ask_first,
                    approved=approved,
                    allowed_wider=wider,
                )
                break
            except NeedsOwnerError as exc:
                question = _question(exc, squad, message)
                if isinstance(exc, WiderError):
                    wider = exc.wider
                refusal = (
                    "not added: the owner did not approve adding "
                    f"{short_name(exc.thread_key)}"
                )
                # The thread the owner decided about, whatever the name finds later.
                who, ask_first = exc.thread_key, None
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
                refusal = (
                    f"not added: the owner did not approve going past the limit ({exc})"
                )
                limit = None
            if (
                await self._ask(context, question, "add a session to a squad")
                is Approval.DENY
            ):
                return refusal
            approved = squad
        done = f"added {short_name(seat.thread_key)} to squad {squad.name}"
        done += direct_note(before, await self._squads.proxies())
        return await introduce(self._send, context, seat, message, done)


def _question(exc: NeedsOwnerError, squad: Squad, message: str) -> Callable[[int], str]:
    """Pick the card for what the owner must approve of a session's joining."""
    if isinstance(exc, WiderError):
        return partial(cards.wider_question, squad, exc.thread_key, exc.wider)
    if isinstance(exc, OutsideError):
        shares = has_instructions(squad.key)
        return partial(cards.outside_question, squad, exc.thread_key, message, shares)
    return partial(cards.keeps_cards_question, squad, exc.thread_key)
