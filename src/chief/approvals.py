"""Approval cards: numbered, answered by id or by thread, first answer wins.

A card is either parked (:meth:`ApprovalBroker.park`: the caller carries on and
awaits ``card.future`` later; it expires after 48h and can be withdrawn) or
asked (:meth:`ApprovalBroker.ask`: the caller blocks and a timeout denies).
Cards live in memory, and are also recorded in the :class:`CardLedger` given to
the broker, so a restart numbers on and can tell what was left open.

A held card (``Card.held``) is one the owner has not been asked yet: it takes no
answer until :meth:`ApprovalBroker.release`, but expires and is withdrawn as usual.

Typed text answers a card only when it is numbered (``yes 2``) or is a reply to
the card itself; ordinary text never does. The dispatcher offers an inbound
message here before starting a turn, so an answer is consumed even while the
thread's session is mid-turn (a turn blocked on an asked card would otherwise
deadlock the reply behind the session lock).
"""

import asyncio
import itertools
import logging
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from enum import Enum
from typing import Protocol

from chief.approval_answers import (
    DENY_ANSWERS,
    Approval,
    parse_answer,
    parse_numbered,
)
from chief.persistence.stopping import end_tasks

__all__ = [
    "Answer",
    "Approval",
    "ApprovalBroker",
    "Card",
    "Resolution",
    "SendCard",
    "Settled",
]

# Fail closed: an unanswered asked card denies after this long.
APPROVAL_TIMEOUT_SECONDS = 600.0
# A parked card blocks nobody, so the owner gets two days to find it.
PENDING_EXPIRY_SECONDS = 48 * 3600.0


class Settled(Enum):
    """How a card closed without the owner answering it."""

    EXPIRED = "expired"
    WITHDRAWN = "withdrawn"
    #: A config reload changed or removed its tool's server, or forbade the tool.
    RELOADED = "reloaded"


@dataclass(frozen=True)
class Answer:
    """The owner's verdict on a card, with any reason given."""

    verdict: Approval
    reason: str = ""


Resolution = Answer | Settled


@dataclass
class Card:
    """One open approval request; ``future`` resolves when it closes.

    The call and its outcome are ``thread_key``'s, on ``channel``. The owner sees and
    answers it in ``shown_in``, worded ``shown_as``; ``placing`` guards showing it.
    While ``notice``, what the squad leader is told of the call, is set, it is held.
    ``told_leader`` names the leader last told of the card, if any.
    """

    id: int
    thread_key: str
    question: str
    future: asyncio.Future[Resolution]
    channel: str = ""
    # The tool call the card asks about, said in a status's reason.
    call: str = ""
    opened: float = field(default_factory=time.monotonic)
    shown_in: str = field(init=False)
    shown_as: str = field(init=False)
    placing: asyncio.Lock = field(default_factory=asyncio.Lock)
    notice: str = ""
    told_leader: str | None = None
    # The subagent whose call this is: its id and agent name, "" for the chat's own.
    subagent: str = ""
    subagent_name: str = ""
    # Whom the message the card asks about is for, "" for any other call.
    addressee: str = ""
    # Called once the owner answers, yes or no; never when it closes unanswered.
    answered: Callable[[], None] | None = None
    timer: asyncio.TimerHandle | None = None

    def __post_init__(self) -> None:
        """Show the card in its own thread until it is placed elsewhere."""
        self.shown_in = self.thread_key
        self.shown_as = self.question

    @property
    def held(self) -> bool:
        """Whether the owner has not been asked yet, and so can't answer it."""
        return bool(self.notice)


SendCard = Callable[[Card], Awaitable[None]]

logger = logging.getLogger(__name__)


class CardLedger(Protocol):
    """Where open cards are recorded, so their numbers outlast the process."""

    async def open(self, thread_key: str, call: str) -> int:
        """Record a card for ``call`` on ``thread_key``; returns its number."""

    async def mark(self, card_id: int, held: bool) -> None:
        """Record whether a card is held."""

    async def answer(self, card_id: int, verdict: str) -> None:
        """Save the owner's verdict; it must be saved before the call runs."""

    async def close(self, card_id: int) -> None:
        """Forget a card with nothing left to tell its session."""


class MemoryLedger:
    """Numbers cards from 1 for the life of the process, and records nothing."""

    def __init__(self) -> None:
        """Start numbering at 1."""
        self._ids = itertools.count(1)

    async def open(self, thread_key: str, call: str) -> int:
        """Take the next number."""
        return next(self._ids)

    async def mark(self, card_id: int, held: bool) -> None:
        """Nothing to record."""

    async def answer(self, card_id: int, verdict: str) -> None:
        """Nothing to save."""

    async def close(self, card_id: int) -> None:
        """Nothing to forget."""


def refusal_text(card_id: int) -> str:
    """What the owner is told when a stop refuses their answer to a card."""
    return (
        f"chief is restarting, so your answer to #{card_id} was not taken "
        "and the call did not run. The chat will be told and can ask again."
    )


class ApprovalBroker:
    """The open cards, numbered by the ledger (from 1 in memory by default)."""

    def __init__(
        self,
        timeout: float = APPROVAL_TIMEOUT_SECONDS,
        expiry: float = PENDING_EXPIRY_SECONDS,
        ledger: CardLedger | None = None,
    ) -> None:
        """Create a broker with no open cards.

        Args:
            timeout: Seconds an asked card waits before it denies.
            expiry: Seconds any card stays open before it expires.
            ledger: Records open cards; None keeps them in memory only.
        """
        self._timeout = timeout
        self._expiry = expiry
        self._ledger: CardLedger = ledger if ledger is not None else MemoryLedger()
        self._closing: set[asyncio.Task[None]] = set()
        self._following: set[asyncio.Task[None]] = set()
        self._cards: dict[int, Card] = {}
        self._stopping = False
        self._refused: list[int] = []
        # Closed cards whose follow-up has not started yet.
        self._untaken: set[int] = set()

    def refuses(self, card_id: int) -> bool:
        """Whether a stop is under way and would refuse an answer to this card."""
        return self._stopping and card_id in self._cards

    def take_refused(self) -> list[int]:
        """The numbers of the answers a stop refused since the last call."""
        refused, self._refused = self._refused, []
        return refused

    def taken(self, card_id: int) -> None:
        """Note that whoever waited on a closed card goes on with it now.

        Args:
            card_id: The card's number.
        """
        self._untaken.discard(card_id)

    def handing_over(self) -> bool:
        """Say whether a card was closed and nobody has gone on with it yet."""
        return bool(self._untaken)

    def withdraw_where(self, asks: Callable[[Card], bool]) -> int:
        """Close every open card a config reload has overtaken; its chat is told.

        Args:
            asks: Says whether a card is one of them.

        Returns:
            How many were closed.
        """
        overtaken = [card for card in self._cards.values() if asks(card)]
        return sum(self._settle(card.id, Settled.RELOADED) for card in overtaken)

    def begin_stop(self) -> None:
        """Keep every open card's row from here on: the daemon is shutting down.

        Call it before anything is cancelled. A card that closes after this is
        left in the ledger, so the next boot tells its session what became of it.
        """
        self._stopping = True

    def follow(self, task: asyncio.Task[None]) -> None:
        """Keep a task that waits on a card, until it ends or the daemon stops.

        Args:
            task: The task.
        """
        self._following.add(task)
        task.add_done_callback(self._following.discard)

    async def aclose(self) -> None:
        """End what follows a card and finish the ledger closes, before the database."""
        await end_tasks(self._following)
        while self._closing:
            outcomes = await asyncio.gather(*self._closing, return_exceptions=True)
            for outcome in outcomes:
                if isinstance(outcome, BaseException):
                    logger.error("could not forget a closed card", exc_info=outcome)

    async def park(
        self,
        thread_key: str,
        question: Callable[[int], str],
        send: SendCard,
        *,
        call: str = "",
    ) -> Card:
        """Open a card and render it, without waiting for the answer.

        Args:
            thread_key: Thread the card belongs to.
            question: Builds the card text from the card's number.
            send: Delivers the card to the owner's surface.
            call: The call the card asks about, named in a restart's notice.

        Returns:
            The card; its ``future`` resolves when it is answered, expires or is
            withdrawn.

        Raises:
            Exception: Whatever ``send`` raised; the card is dropped.
        """
        loop = asyncio.get_running_loop()
        card_id = await self._ledger.open(thread_key, call)
        card = Card(
            card_id, thread_key, question(card_id), loop.create_future(), call=call
        )
        self._cards[card_id] = card
        self._start_expiry(card)

        def closed(future: asyncio.Future[Resolution]) -> None:
            if card.timer is not None:
                card.timer.cancel()
            self._cards.pop(card_id, None)
            # Only a card cancelled before it closed is forgotten here. Otherwise its
            # caller forgets it (finish), and a stop keeps every row for the next boot.
            if self._stopping or not future.cancelled():
                return
            task = asyncio.create_task(self._ledger.close(card_id))
            self._closing.add(task)
            task.add_done_callback(self._closing.discard)

        card.future.add_done_callback(closed)
        try:
            await send(card)
        except Exception:
            # Never shown, so the call did not run; forget the row now.
            self._cards.pop(card_id, None)
            self.taken(card_id)
            card.future.cancel()
            await self._ledger.close(card_id)
            raise
        except BaseException:
            # Cancelled mid-send: the row stays only for a stop (see begin_stop).
            self._cards.pop(card_id, None)
            self.taken(card_id)
            card.future.cancel()
            raise
        return card

    async def ask(
        self,
        thread_key: str,
        question: str | Callable[[int], str],
        send: SendCard,
        *,
        call: str = "",
    ) -> Approval:
        """Open a card and block until it is answered (or time out to deny).

        Args:
            thread_key: Thread the card belongs to.
            question: Card text shown to the owner, or a builder of it from the
                card's number.
            send: Delivers the card to the owner's surface.
            call: The call the card asks about, named in a restart's notice.

        Returns:
            The owner's verdict; ``DENY`` when the card closes unanswered.
        """
        text = question if callable(question) else lambda _card_id: question
        card = await self.park(thread_key, text, send, call=call)
        try:
            resolution = await asyncio.wait_for(
                asyncio.shield(card.future), self._timeout
            )
        except TimeoutError:
            resolution = Settled.EXPIRED
        except asyncio.CancelledError:
            # Nobody is left to hear the outcome, so forget the card (a stop keeps it).
            if not self._stopping:
                await self.finish(card.id)
            raise
        finally:
            self._settle(card.id, Settled.EXPIRED)
            self.taken(card.id)
        if not self._stopping:
            await self.finish(card.id)
        return resolution.verdict if isinstance(resolution, Answer) else Approval.DENY

    async def keep(self, card_id: int, verdict: Approval) -> None:
        """Save the owner's verdict in the ledger before the card's call runs.

        Args:
            card_id: The card's number.
            verdict: The owner's verdict.

        Raises:
            Exception: Whatever the ledger raised; the call must not run unsaved.
        """
        await self._ledger.answer(card_id, verdict.value)

    async def finish(self, card_id: int) -> None:
        """Forget a card with nothing left to tell; a failure is logged.

        Args:
            card_id: The card's number.
        """
        try:
            await self._ledger.close(card_id)
        except Exception:
            logger.exception("could not forget closed card #%d", card_id)

    def answer(self, card_id: int, text: str, reason: str = "") -> bool:
        """Answer one card by its number; anything but a clear yes denies.

        Args:
            card_id: The card's number.
            text: The owner's answer.
            reason: Why, when the owner said.

        Returns:
            True when this answer closed the card; False when it is not open or
            still held.
        """
        card = self._cards.get(card_id)
        if card is not None and card.held:
            return False
        return self._answer(card_id, Answer(parse_answer(text), reason))

    def resolve(self, thread_key: str, text: str) -> bool:
        """Consume an inbound message that answers a card by its number.

        Args:
            thread_key: Thread the message arrived on; the card must show there.
            text: The inbound message text.

        Returns:
            True when the message answered a card (and so must not start a turn).
        """
        numbered = parse_numbered(text)
        if numbered is None:
            return False
        verdict, card_id = numbered
        if all(card.id != card_id for card in self.pending(thread_key)):
            return False
        return self._answer(card_id, Answer(verdict))

    def answer_card(self, thread_key: str, question: str, text: str) -> bool:
        """Answer the card a message reacted or replied to, found by its text.

        Args:
            thread_key: Thread the message arrived on.
            question: Text of the message reacted or replied to.
            text: The answer; anything but a clear yes denies.

        Returns:
            True when this answer closed a card shown in the thread.
        """
        for card in self.pending(thread_key):
            if card.shown_as.strip() == question.strip():
                break
        else:
            return False
        verdict = parse_answer(text)
        reason = text.strip()
        if verdict is not Approval.DENY or reason.lower() in DENY_ANSWERS:
            reason = ""
        return self._answer(card.id, Answer(verdict, reason))

    async def release(self, card: Card) -> None:
        """Let the owner answer a held card, with the whole expiry ahead of it.

        Args:
            card: The open card.
        """
        card.notice = ""
        self._start_expiry(card)
        await self.record(card)

    async def record(self, card: Card) -> None:
        """Record in the ledger whether the card is held now; a failure is logged.

        Args:
            card: The open card.
        """
        try:
            await self._ledger.mark(card.id, card.held)
        except Exception:
            logger.exception("failed to record whether card #%d is held", card.id)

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

    def drop(self, thread_key: str) -> None:
        """Withdraw every open card of a thread that is gone; nothing is saved.

        Args:
            thread_key: The deleted thread.
        """
        for card in [c for c in self._cards.values() if c.thread_key == thread_key]:
            self._settle(card.id, Settled.WITHDRAWN)

    def pending(self, thread_key: str) -> list[Card]:
        """List the open cards the owner answers in a thread.

        Args:
            thread_key: Thread to look up.

        Returns:
            The open cards that are not held, oldest first.
        """
        return [
            c for c in self._cards.values() if c.shown_in == thread_key and not c.held
        ]

    def open_cards(self) -> list[Card]:
        """List every open card, held ones too, on any thread, oldest first."""
        return list(self._cards.values())

    def _start_expiry(self, card: Card) -> None:
        """Expire a card a full wait from now, whatever it had left."""
        if card.timer is not None:
            card.timer.cancel()
        card.timer = asyncio.get_running_loop().call_later(
            self._expiry, self._settle, card.id, Settled.EXPIRED
        )

    def _answer(self, card_id: int, resolution: Resolution) -> bool:
        """Close a card with an owner's answer, or refuse it while chief stops.

        A refused answer leaves the card open and its call unrun; the next boot
        tells the chat the call did not run.
        """
        if not self._stopping:
            card = self._cards.get(card_id)
            settled = self._settle(card_id, resolution)
            if settled and card is not None and card.answered is not None:
                card.answered()
            return settled
        if card_id in self._cards:
            self._refused.append(card_id)
        return True

    def _settle(self, card_id: int, resolution: Resolution) -> bool:
        """Close a card with ``resolution``; False when it was already closed."""
        card = self._cards.pop(card_id, None)
        if card is None or card.future.done():
            return False
        self._untaken.add(card_id)
        card.future.set_result(resolution)
        return True
