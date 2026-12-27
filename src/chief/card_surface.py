"""Where an approval card shows, and moving it while it is open.

An owner thread gets its card on its own surface. A thread whose surface reaches
a non-owner (a stranger's 1:1, a group) does not: its card renders only in the
web cockpit (the hub tap, replayed to a late watcher by ``/events``), and a
one-line pointer on the owner's primary surface makes sure the owner notices it.

A placer may name another thread for a thread's cards: a squad member's show in
its leader's. The call stays its own thread's, and so does the outcome.
"""

import logging
from collections.abc import Awaitable, Callable
from typing import NamedTuple

from chief.approvals import ApprovalBroker, Card, SendCard
from chief.card_frame import card_frame, tagged
from chief.dispatch import WEB_CHANNEL, Dispatcher
from chief.policy import Audience
from chief.tools import ToolContext

logger = logging.getLogger(__name__)

# Tells the owner a card is waiting in a thread they can't answer on.
Pointer = Callable[[str], Awaitable[None]]


class Elsewhere(NamedTuple):
    """The thread another thread's cards show in, and whose name they carry."""

    channel: str
    thread_key: str
    member: str


# Says where a thread's cards show; None is in the thread itself.
Placer = Callable[[str], Awaitable[Elsewhere | None]]


async def _own_thread(thread_key: str) -> Elsewhere | None:
    return None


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

    def set_placer(self, placer: Placer) -> None:
        """Attach what decides where cards show, which is built later.

        Args:
            placer: Says where a thread's cards show.
        """
        self._placer = placer

    def sender(self, ctx: ToolContext) -> SendCard:
        """Build the delivery of one call's card.

        Args:
            ctx: Where the call was made.

        Returns:
            What the broker calls with the opened card.
        """

        async def send(card: Card) -> None:
            card.channel = ctx.channel
            await self._show(card, first=True)

        return send

    def closed(self, card: Card, verdict: str) -> None:
        """Take a card off the web page it shows on.

        Args:
            card: The card.
            verdict: How it closed.
        """
        self._dispatcher.tapped(
            card.shown_in,
            {
                "type": "approval_resolved",
                "thread": card.shown_in,
                "id": card.id,
                "verdict": verdict,
            },
        )

    async def refresh(self) -> None:
        """Move every open card whose place changed.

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
            place = await self._placer(card.thread_key)
            thread = place.thread_key if place else card.thread_key
            if card.future.done() or (thread == card.shown_in and not first):
                return
            # Nothing awaited until the new frame is out: an answer in between
            # would close the card on one page and leave it on the other.
            if thread != card.shown_in:
                self.closed(card, "moved")
            card.shown_in = thread
            card.shown_as = (
                tagged(card.question, place.member) if place else card.question
            )
            self._dispatcher.tapped(thread, card_frame(card))
            await self._send(card, place.channel if place else card.channel)

    async def _send(self, card: Card, channel: str) -> None:
        """Send a card on its thread's channel, or point the owner to it."""
        thread = card.shown_in
        if self._audience is not None and not self._audience(channel, thread):
            if self._pointer is not None:
                await self._pointer(thread)
        elif channel != WEB_CHANNEL:  # web's card frame is enough (#267)
            await self._dispatcher.adapter(channel).send(thread, card.shown_as)
