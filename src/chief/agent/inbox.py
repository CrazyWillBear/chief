"""Mid-turn injection inbox: owner messages offered to a running turn.

A session's inbox is open only while a turn holds its lock. The tool loop
drains it after each tool batch (and before finishing on a text-only answer),
so the agent sees the message on its very next model call. Whatever the turn
never reached — an error, a stop, the turn's post-model tail — is
handed back on close through each item's ``on_leftover``, so the caller can run
it as an ordinary queued turn. Only a crash or restart in that handoff loses
one, exactly as it would a normally queued message.

The turn's context hooks (memory recall, sender gating) ran once for the
turn's own text; injected text inherits that owner context and is not
re-screened or recalled against.

What the loop takes are ready user messages, each stamped with when its text
*arrived* — not with the later tool boundary that picks it up.

Mail (a message from another session or a subagent) is not held here: it is a
``peer_messages`` row, and the inbox only notes that one is waiting. The turn
reads every unread row, at its start and wherever the loop drains the inbox;
storing the message marks its row read, so mail a turn never reaches is simply
still unread.
"""

import asyncio
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any, Protocol

from chief.agent.timestamps import user_message
from chief.persistence.models import PeerMessageRow
from chief.provider.images import MAIL_ID_KEY, NOTE_KEY

# Delivers an answer the model finished while an injected owner message was
# already waiting, before the turn continues on that message (see
# ``chief.agent.loop.run_turn``).
OnInterim = Callable[[str], Awaitable[None]]


# Loads the thread's unread mail, oldest first.
LoadMail = Callable[[], Awaitable[list[PeerMessageRow]]]


# Builds the user messages that rows of mail are read as.
AsMessages = Callable[[list[PeerMessageRow]], Awaitable[list[dict[str, Any]]]]


# Given a user message that mail is read as, for whoever has the thread on screen.
OnMail = Callable[[dict[str, Any]], None]


# What opened a turn: each piece of mail's sender, with the squad key it carries.
WokenBy = frozenset[tuple[str, str | None]]


async def _no_mail() -> list[PeerMessageRow]:
    return []


def mail_message(row: PeerMessageRow) -> dict[str, Any]:
    """Build the user message a transcript holds for a saved message.

    Args:
        row: The saved message.
    """
    message = {
        **user_message(
            row.text, row.created_at, sender=row.sender_label, injected=True
        ),
        MAIL_ID_KEY: row.id,
    }
    if row.wake is False:
        message[NOTE_KEY] = True
    return message


async def one_each(rows: list[PeerMessageRow]) -> list[dict[str, Any]]:
    """Build one user message per row of mail, in order.

    Args:
        rows: The mail.
    """
    return [mail_message(row) for row in rows]


class Injections(Protocol):
    """What the tool loop needs of an inbox (:class:`Inbox` satisfies it)."""

    def pending(self) -> bool:
        """Report whether any message is waiting."""
        ...

    async def take(self) -> list[dict[str, Any]]:
        """Drain the waiting messages as user messages."""
        ...

    def committed(self) -> None:
        """Note that every message taken so far is stored."""
        ...


@dataclass(frozen=True)
class Injected:
    """One message offered to a running turn.

    Attributes:
        text: The message text.
        on_consumed: Async hook fired as the loop takes it (stream the inbound
            frame, publish to the bus).
        on_leftover: Sync hook to requeue it when the turn ends first.
        at: When it arrived, in epoch seconds (the offer, by default).
        on_committed: Sync hook fired once it is stored in the transcript.
        sender: Who sent it, stored on the message (``SENDER_KEY``). Required:
            a peer's message must never inherit the owner's tag.
    """

    text: str
    on_consumed: Callable[[], Awaitable[None]]
    on_leftover: Callable[[], None]
    at: float = field(default_factory=time.time)
    on_committed: Callable[[], None] = field(kw_only=True, default=lambda: None)
    sender: str = field(kw_only=True)


class Inbox:
    """Offers accepted only between ``open`` and ``close``."""

    def __init__(
        self,
        load_mail: LoadMail = _no_mail,
        as_messages: AsMessages = one_each,
        on_read: Callable[[], None] = lambda: None,
        on_drained: Callable[[], None] = lambda: None,
    ) -> None:
        """Create a closed, empty inbox.

        Args:
            load_mail: Loads the thread's unread mail.
            as_messages: Builds the user messages it is read as; one per row by
                default.
            on_read: Called each time the running turn has read some mail.
            on_drained: Called each time the running turn has looked for unread
                mail, whether or not there was any.
        """
        self._load_mail = load_mail
        self._as_messages = as_messages
        self._on_read = on_read
        self._on_drained = on_drained
        # Mail waiting for the running turn, with its hook for a turn that ends
        # first; and the mail this turn already read, by id.
        self._mail: dict[str, Callable[[], None]] = {}
        self._mail_read: dict[str, PeerMessageRow] = {}
        self._on_mail: OnMail | None = None  # the running turn's
        self._context = False  # whether a post that wakes no one here is unread
        self._open = False
        self._items: list[Injected] = []
        self._taken: list[Injected] = []  # by the loop, not yet stored
        #: Set from a take until its messages are stored (``committed``).
        self.handing_over = False

    def open(self, on_mail: OnMail | None = None) -> None:
        """Start accepting offers.

        Args:
            on_mail: Given each user message the turn reads its mail as.
        """
        self._on_mail = on_mail
        self._open = True

    def offer(self, item: Injected) -> bool:
        """Queue ``item`` for the running turn.

        Args:
            item: The message to offer.

        Returns:
            False when no turn is running, else True.
        """
        if not self._open:
            return False
        self._items.append(item)
        return True

    def offer_mail(self, mail_id: str, on_leftover: Callable[[], None]) -> bool:
        """Note that a saved message is waiting for the running turn.

        Args:
            mail_id: The saved message's id.
            on_leftover: Sync hook fired when the turn ends without reading it.

        Returns:
            False when no turn is running, else True.
        """
        if not self._open:
            return False
        # A drain may have read the row between its save and this offer.
        if mail_id not in self._mail_read:
            self._mail[mail_id] = on_leftover
        return True

    def note_context(self) -> None:
        """Note an unread group chat post that is not to wake this session.

        A running turn reads it after its next tool batch, and is not kept going for it.
        """
        self._context = self._open

    def pending(self) -> bool:
        """Report whether any message is waiting."""
        return bool(self._items or self._mail)

    def mail_from(self) -> WokenBy:
        """The senders of the mail this turn has read so far, with its squad keys.

        Notes (``wake`` false) are left out: they start no turn, so they say
        nothing about what did.
        """
        return frozenset(
            (row.sender, row.squad_key)
            for row in self._mail_read.values()
            if row.wake is not False
        )

    def read_ids(self) -> frozenset[str]:
        """The ids of the mail and posts this turn has read; none between turns."""
        return frozenset(self._mail_read)

    async def take(self) -> list[dict[str, Any]]:
        """Drain every queued message as an arrival-stamped user message.

        Offered messages come back in arrival order, each firing its consume
        hook, then the unread mail. Items leave one at a time, so a raising hook
        leaves the rest for ``close``. A cancelled take leaves them all for it.

        Returns:
            The user messages taken.
        """
        self.handing_over = True
        try:
            return await self._drain()
        except asyncio.CancelledError:
            # Nothing of this take is stored, so each message goes back.
            self._items[:0], self._taken = self._taken, []
            raise

    async def _drain(self) -> list[dict[str, Any]]:
        """Take the offered messages, then the unread mail."""
        taken = []
        while self._items:
            item = self._items.pop(0)
            # Listed before its hook runs, so a cancel in the hook puts it back too.
            self._taken.append(item)
            await item.on_consumed()
            taken.append(
                user_message(item.text, item.at, sender=item.sender, injected=True)
            )
        if self._mail or self._context:
            taken += await self.take_mail()
        return taken

    async def take_mail(self) -> list[dict[str, Any]]:
        """Read all of the thread's unread mail, noted here or not.

        Returns:
            The injected user messages it is read as, oldest first.
        """
        noted, self._context = list(self._mail), False
        rows = await self._load_mail()
        self._mail_read.update({row.id: row for row in rows})
        for mail_id in (*noted, *(row.id for row in rows)):
            self._mail.pop(mail_id, None)
        self._on_drained()
        if rows:
            self._on_read()
        messages = await self._as_messages(rows)
        if self._on_mail is not None:
            for message in messages:
                self._on_mail(message)
        return messages

    def committed(self) -> None:
        """Fire the stored hook of every message taken so far."""
        self.handing_over = False
        taken, self._taken = self._taken, []
        for item in taken:
            item.on_committed()

    def close(self) -> None:
        """Stop accepting and hand every untaken message back for requeueing."""
        self._open = self._context = self.handing_over = False
        items, self._items = self._items, []
        mail, self._mail = self._mail, {}
        self._mail_read.clear()
        for on_leftover in (*(item.on_leftover for item in items), *mail.values()):
            on_leftover()
