"""Where an approval card shows, and moving it while it is open.

An owner thread gets its card on its own surface. A thread whose surface reaches
a non-owner (a stranger's 1:1, a group) does not: its card renders only in the
web cockpit (the hub tap, replayed to a late watcher by ``/events``), and a
one-line pointer on the owner's primary surface makes sure the owner notices it.

A placer may name another thread for a thread's cards: a squad member's show in
its leader's, and a session's with a proxy in the proxy's. The call stays its own
thread's, and so does the outcome.

A squad member's call given a notice is held instead: its leader is told, and the
owner sees a card only once it escalates the call, or when nobody is left to.
"""

import logging
from collections.abc import Awaitable, Callable
from typing import NamedTuple

from chief.approvals import ApprovalBroker, Card, SendCard
from chief.card_frame import card_frame, noted, tagged
from chief.dispatch import WEB_CHANNEL, Dispatcher
from chief.gate_held import leader_dropped, leader_expired, leader_notice
from chief.owner import WEB_MAIN
from chief.peers.envelope import CHIEF
from chief.persistence.models import GATED_CALL
from chief.policy import Audience
from chief.tools import ToolContext

logger = logging.getLogger(__name__)

# Tells the owner a card is waiting in a thread they can't answer on.
Pointer = Callable[[str], Awaitable[None]]


class Elsewhere(NamedTuple):
    """The thread another thread's cards show in, and whose name they carry.

    Attributes:
        channel: That thread's channel.
        thread_key: That thread.
        name: What its cards call the thread they are from, such as ``member a``.
        leader: The (channel, thread) of the squad leader that hears of its held
            calls first; None when nobody leads it, so none is held.
        outside: Whether the thread's own chat has someone other than the owner in
            it; its held calls are then framed as untrusted text for the leader.
    """

    channel: str
    thread_key: str
    name: str
    leader: tuple[str, str] | None = None
    outside: bool = False


# Says where a thread's cards show; None is in the thread itself.
Placer = Callable[[str], Awaitable[Elsewhere | None]]
# (channel, thread, text, sender): deliver a message to a session, as its sender.
Tell = Callable[[str, str, str, str], Awaitable[None]]
# Says a card of this thread changed where it shows or whether it is open.
Changed = Callable[[str], None]


async def _own_thread(thread_key: str) -> Elsewhere | None:
    return None


async def _tell_nobody(channel: str, thread_key: str, text: str, sender: str) -> None:
    return None


def _sender(thread_key: str, card_id: int, outside: bool) -> str:
    """Name who a leader's notice of a held call is from.

    A member whose chat has others in it is named as itself, so the leader's turn
    over the notice is not charged to the squad (``SquadService.charged_to``).
    """
    return f"{thread_key}{GATED_CALL}{card_id})" if outside else CHIEF


def _pointer_text(thread_key: str) -> str:
    """Build the one-line pointer for a card shown in a non-owner thread."""
    return f"approval pending in thread {thread_key} — answer in the web cockpit"


def card_pointer(dispatcher: Dispatcher, target: tuple[str, str]) -> Pointer:
    """Build a sender of a one-line card pointer to the owner's primary surface.

    Best effort: a send failure is logged, not raised.

    Args:
        dispatcher: Resolves the target channel's adapter.
        target: The ``(channel, thread)`` of the owner's primary surface.

    Returns:
        An async callable taking the non-owner thread key.
    """
    channel, thread = target

    async def point(thread_key: str) -> None:
        # A dead primary channel must not turn the card into a failed tool call;
        # the card still waits in the cockpit.
        try:
            await dispatcher.adapter(channel).send(thread, _pointer_text(thread_key))
        except Exception:
            logger.exception("failed to send the card pointer for %s", thread_key)

    return point


class CardSurface:
    """Shows open cards to the owner and keeps them where they belong."""

    def __init__(
        self,
        dispatcher: Dispatcher,
        approvals: ApprovalBroker,
        audience: Audience | None = None,
        pointer: Pointer | None = None,
    ) -> None:
        """Show every card in its own thread until a placer is set.

        Args:
            dispatcher: Taps web clients and resolves channel adapters.
            approvals: Broker holding the open cards.
            audience: Tells whether a thread's surface is the owner's; None treats
                every thread as the owner's (unit-test wiring).
            pointer: Notifies the owner of a card shown in a non-owner thread.
        """
        self.approvals = approvals
        self._dispatcher = dispatcher
        self._audience = audience
        self._pointer = pointer
        self._placer: Placer = _own_thread
        self._tell: Tell = _tell_nobody
        self._changed: list[Changed] = []
        self._subagent_name: Callable[[str], str] = lambda run_id: ""

    def set_subagent_names(self, name: Callable[[str], str]) -> None:
        """Attach what names the subagent a card's call came from.

        Args:
            name: Gives a running subagent's agent name by its id.
        """
        self._subagent_name = name

    def also_on_change(self, changed: Changed) -> None:
        """Add a callback for what :meth:`set_placer`'s ``changed`` is told.

        Args:
            changed: Told the thread of a card.
        """
        self._changed.append(changed)

    def _touched(self, thread_key: str) -> None:
        for changed in self._changed:
            changed(thread_key)

    def set_placer(self, placer: Placer, tell: Tell, changed: Changed) -> None:
        """Attach what decides where cards show, which is built later.

        Args:
            placer: Says where a thread's cards show.
            tell: Reaches a leader about a held call.
            changed: Told the thread of a card whenever its card shows, moves,
                is held or closes, so a page can show the card's state.
        """
        self._placer = placer
        self._tell = tell
        self._changed.append(changed)

    def sender(self, ctx: ToolContext, notice: str = "") -> SendCard:
        """Build the delivery of one call's card.

        Args:
            ctx: Where the call was made.
            notice: The call and why it was stopped. With one, a squad member's
                call is held for its leader.

        Returns:
            What the broker calls with the opened card.
        """

        async def send(card: Card) -> None:
            card.channel, card.notice = ctx.channel, notice
            card.addressee, card.answered = ctx.addressee, ctx.answered
            if ctx.subagent:
                card.subagent = ctx.subagent
                card.subagent_name = self._subagent_name(ctx.subagent)
            # However a card ends, its thread's page must redraw.
            card.future.add_done_callback(lambda _f: self._touched(card.thread_key))
            if notice:
                await self.approvals.record(card)
            await self._show(card, first=True)

        return send

    def closed(self, card: Card, verdict: str) -> None:
        """Take a card off the web page it shows on.

        Args:
            card: The card.
            verdict: How it closed.
        """
        # Main can show any chat's card (/approvals), so it hears of every close.
        for thread in dict.fromkeys((card.shown_in, WEB_MAIN)):
            frame: dict[str, object] = {
                "type": "approval_resolved",
                "thread": thread,
                "id": card.id,
                "verdict": verdict,
            }
            self._dispatcher.tapped(thread, frame)

    async def escalate(self, card: Card, note: str) -> bool:
        """Ask the owner about a held call.

        Args:
            card: The held call's card.
            note: What the leader tells the owner about it; may be empty.

        Returns:
            False when the call is no longer held, so nothing was asked.

        Raises:
            Exception: Whatever sending the card raised; the call stays held, so
                the leader can escalate it again.
        """
        async with card.placing:
            if card.future.done() or not card.held:
                return False
            held = card.notice, card.question, card.shown_in
            card.question = noted(card.question, note)
            await self.approvals.release(card)
            try:
                await self._place(card, first=True)
            except BaseException:
                # The web page may have shown it already, and been answered there.
                if not card.future.done():
                    self.closed(card, "moved")
                    card.notice, card.question, card.shown_in = held
                    await self.approvals.record(card)
                raise
            return True

    async def lapsed(self, card: Card) -> None:
        """Tell the leader that a held call expired (best effort).

        Args:
            card: The expired card.
        """
        await self._tell_leader(
            card.thread_key,
            card.id,
            lambda _outside: leader_expired(card.thread_key, card.id),
        )

    async def dropped(self, thread_key: str, card_id: int, call: str) -> None:
        """Tell the leader that a held call was cut short by a restart (best effort).

        Args:
            thread_key: The member whose call it was.
            card_id: The call's number.
            call: The call, by tool name and arguments.
        """
        await self._tell_leader(
            thread_key,
            card_id,
            lambda outside: leader_dropped(thread_key, card_id, call, outside=outside),
        )

    async def _tell_leader(
        self, thread_key: str, card_id: int, text: Callable[[bool], str]
    ) -> None:
        """Send the leader of a held call of ``thread_key`` the text ``text`` builds.

        ``text`` is given whether the thread's own chat has others in it.
        """
        try:
            place = await self._placer(thread_key)
            if place is not None and place.leader is not None:
                await self._tell(
                    *place.leader,
                    text(place.outside),
                    _sender(thread_key, card_id, place.outside),
                )
        except Exception:
            logger.exception("failed to tell the leader about held call #%d", card_id)

    async def refresh(self) -> None:
        """Move every open card whose place changed.

        A held call's new leader is told of it; with none left, the owner is asked.

        Best effort: a card that can't be sent is logged, and is still answerable
        in its new place by its number.
        """
        for card in self.approvals.open_cards():
            try:
                await self._show(card, first=False)
            except Exception:
                logger.exception("failed to move card #%d", card.id)

    async def _show(self, card: Card, *, first: bool) -> None:
        """Show a card where it belongs now, unless it is there already."""
        async with card.placing:
            await self._place(card, first=first)

    async def _place(self, card: Card, *, first: bool) -> None:
        """Do what :meth:`_show` does, with ``card.placing`` held."""
        place = await self._placer(card.thread_key)
        thread = place.thread_key if place else card.thread_key
        if card.future.done():
            return
        if card.held:
            if place is not None and place.leader is not None:
                await self._hold(card, *place.leader, place.outside)
                return
            await self.approvals.release(card)
            if card.future.done():  # answered while the hold was released
                return
            first = True
        if thread == card.shown_in and not first:
            return
        # Nothing awaited until the new frame is out: an answer in between
        # would close the card on one page and leave it on the other.
        if not first:
            self.closed(card, "moved")
        card.shown_in = thread
        card.shown_as = tagged(card.question, place.name) if place else card.question
        self._dispatcher.tapped(thread, card_frame(card))
        self._touched(card.thread_key)
        await self._send(card, place.channel if place else card.channel)

    async def _hold(self, card: Card, channel: str, leader: str, outside: bool) -> None:
        """Tell the leader of a held call, unless it was told already."""
        if card.told_leader == leader:
            return
        text = leader_notice(card.thread_key, card.id, card.notice, outside=outside)
        await self._tell(
            channel, leader, text, _sender(card.thread_key, card.id, outside)
        )
        # Only now: a leader that could not be told is tried again on a refresh.
        card.told_leader = leader
        card.shown_in = leader
        self._touched(card.thread_key)

    async def _send(self, card: Card, channel: str) -> None:
        """Send a card on its thread's channel, or point the owner to it."""
        thread = card.shown_in
        if self._audience is not None and not self._audience(channel, thread):
            if self._pointer is not None:
                await self._pointer(thread)
        elif channel != WEB_CHANNEL:  # web's card frame is enough (#267)
            await self._dispatcher.adapter(channel).send(thread, card.shown_as)
