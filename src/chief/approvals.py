"""Approval cards: numbered, answered by id or by thread, first answer wins.

A card is either parked (:meth:`ApprovalBroker.park`: the caller carries on and
awaits ``card.future`` later; it expires after 48h and can be withdrawn) or
asked (:meth:`ApprovalBroker.ask`: the caller blocks and a timeout denies).
Cards live in memory only. Never park a card on a thread typed text answers: it
would consume every owner message there until it closed.

The dispatcher offers an inbound message here before starting a turn, so an
answer is consumed even while the thread's session is mid-turn (a turn blocked
on an asked card would otherwise deadlock the reply behind the session lock).
"""

import asyncio
import itertools
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from enum import Enum


class Approval(Enum):
    """The owner's answer to an approval card."""

    DENY = "deny"
    ONCE = "once"  # approve this one call
    ALWAYS = "always"  # approve and stop asking about this tool (#187)


# "always" must be checked before the plain yes-set so it wins.
ALWAYS_ANSWERS = frozenset({"always", "always allow", "a", "aa"})
YES_ANSWERS = frozenset({"yes", "y", "approve", "approved", "ok"})

# Fail closed: an unanswered asked card denies after this long.
APPROVAL_TIMEOUT_SECONDS = 600.0
# A parked card blocks nobody, so the owner gets two days to find it.
PENDING_EXPIRY_SECONDS = 48 * 3600.0

PENDING_NOTE = (
    "\n\nA tool call answered 'waiting for owner approval (#N)' has NOT run yet: "
    "do not act or report as if it succeeded until its result arrives as a new "
    "message."
)


class Settled(Enum):
    """How a card closed without the owner answering it."""

    EXPIRED = "expired"
    WITHDRAWN = "withdrawn"


def parse_answer(text: str) -> Approval:
    """Map a free-text card answer to an Approval; anything unclear denies.

    Args:
        text: The owner's reply to the card.

    Returns:
        ``ALWAYS`` or ``ONCE`` for a clear yes, otherwise ``DENY``.
    """
    answer = text.strip().lower()
    if answer in ALWAYS_ANSWERS:
        return Approval.ALWAYS
    if answer in YES_ANSWERS:
        return Approval.ONCE
    return Approval.DENY


@dataclass(frozen=True)
class Answer:
    """The owner's verdict on a card, with any reason given."""

    verdict: Approval
    reason: str = ""


Resolution = Answer | Settled


@dataclass
class Card:
    """One open approval request; ``future`` resolves when it closes."""

    id: int
    thread_key: str
    question: str
    future: asyncio.Future[Resolution]


SendCard = Callable[[Card], Awaitable[None]]


class ApprovalBroker:
    """The open cards, numbered from 1 for the life of the process."""

    def __init__(
        self,
        timeout: float = APPROVAL_TIMEOUT_SECONDS,
        expiry: float = PENDING_EXPIRY_SECONDS,
    ) -> None:
        """Create a broker with no open cards.

        Args:
            timeout: Seconds an asked card waits before it denies.
            expiry: Seconds any card stays open before it expires.
        """
        self._timeout = timeout
        self._expiry = expiry
        self._ids = itertools.count(1)
        self._cards: dict[int, Card] = {}

    async def park(
        self, thread_key: str, question: Callable[[int], str], send: SendCard
    ) -> Card:
        """Open a card and render it, without waiting for the answer.

        Args:
            thread_key: Thread the card belongs to.
            question: Builds the card text from the card's number.
            send: Delivers the card to the owner's surface.

        Returns:
            The card; its ``future`` resolves when it is answered, expires or is
            withdrawn.

        Raises:
            Exception: Whatever ``send`` raised; the card is dropped.
        """
        loop = asyncio.get_running_loop()
        card_id = next(self._ids)
        card = Card(card_id, thread_key, question(card_id), loop.create_future())
        self._cards[card_id] = card
        timer = loop.call_later(self._expiry, self._settle, card_id, Settled.EXPIRED)

        def closed(_future: asyncio.Future[Resolution]) -> None:
            timer.cancel()
            self._cards.pop(card_id, None)

        card.future.add_done_callback(closed)
        try:
            await send(card)
        except BaseException:
            self._cards.pop(card_id, None)
            card.future.cancel()
            raise
        return card

    async def ask(self, thread_key: str, question: str, send: SendCard) -> Approval:
        """Open a card and block until it is answered (or time out to deny).

        Args:
            thread_key: Thread the card belongs to.
            question: Card text shown to the owner.
            send: Delivers the card to the owner's surface.

        Returns:
            The owner's verdict; ``DENY`` when the card closes unanswered.
        """
        card = await self.park(thread_key, lambda _card_id: question, send)
        try:
            resolution = await asyncio.wait_for(
                asyncio.shield(card.future), self._timeout
            )
        except TimeoutError:
            return Approval.DENY
        finally:
            # No-op once answered; closes a timed-out or cancelled card.
            self._settle(card.id, Settled.EXPIRED)
        return resolution.verdict if isinstance(resolution, Answer) else Approval.DENY

    def answer(self, card_id: int, text: str, reason: str = "") -> bool:
        """Answer one card by its number; anything but a clear yes denies.

        Args:
            card_id: The card's number.
            text: The owner's answer.
            reason: Why, when the owner said.

        Returns:
            True when this answer closed the card; False when it is not open.
        """
        return self._settle(card_id, Answer(parse_answer(text), reason))

    def resolve(self, thread_key: str, text: str) -> bool:
        """Try to consume an inbound message as an answer to the newest card.

        Args:
            thread_key: Thread whose newest open card the message may answer.
            text: The inbound message text.

        Returns:
            True when the message answered a card (and so must not start a
            turn); False when the thread has none open.
        """
        cards = self.pending(thread_key)
        return bool(cards) and self.answer(cards[-1].id, text)

    def withdraw(self, card_id: int, thread_key: str) -> bool:
        """Close a card its own thread no longer wants.

        Args:
            card_id: The card's number.
            thread_key: Thread asking; it must be the card's own.

        Returns:
            True when the card was open on that thread.
        """
        card = self._cards.get(card_id)
        if card is None or card.thread_key != thread_key:
            return False
        return self._settle(card_id, Settled.WITHDRAWN)

    def pending(self, thread_key: str) -> list[Card]:
        """List the cards still open on a thread.

        Lets a late subscriber (dashboard reconnect) render them.

        Args:
            thread_key: Thread to look up.

        Returns:
            The open cards, oldest first.
        """
        return [c for c in self._cards.values() if c.thread_key == thread_key]

    def _settle(self, card_id: int, resolution: Resolution) -> bool:
        """Close a card with ``resolution``; False when it was already closed."""
        card = self._cards.pop(card_id, None)
        if card is None or card.future.done():
            return False
        card.future.set_result(resolution)
        return True
