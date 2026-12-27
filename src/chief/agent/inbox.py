"""Mid-turn injection inbox: owner messages offered to a running turn.

A session's inbox is open only while a turn holds its lock. The tool loop
drains it after each tool batch (and before finishing on a text-only answer),
so the agent sees the message on its very next model call. Whatever the turn
never reached — an error, the iteration limit, the turn's post-model tail — is
handed back on close through each item's ``on_leftover``, so the caller can run
it as an ordinary queued turn. Only a crash or restart in that handoff loses
one, exactly as it would a normally queued message.

The turn's context hooks (memory recall, sender gating) ran once for the
turn's own text; injected text inherits that owner context and is not
re-screened or recalled against.

What the loop takes are ready user messages, each stamped with when its text
*arrived* — not with the later tool boundary that picks it up.
"""

import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any, Protocol

from chief.agent.timestamps import user_message

# Delivers an answer the model finished while an injected owner message was
# already waiting, before the turn continues on that message (see
# ``chief.agent.loop.run_turn``).
OnInterim = Callable[[str], Awaitable[None]]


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

    def __init__(self) -> None:
        """Create a closed, empty inbox."""
        self._open = False
        self._items: list[Injected] = []
        self._taken: list[Injected] = []  # by the loop, not yet stored

    def open(self) -> None:
        """Start accepting offers."""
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

    def pending(self) -> bool:
        """Report whether any message is waiting."""
        return bool(self._items)

    async def take(self) -> list[dict[str, Any]]:
        """Drain every queued message as an arrival-stamped user message.

        Messages come back in arrival order, each firing its consume hook. Items
        leave one at a time, so a raising hook leaves the rest for ``close``.

        Returns:
            The user messages taken.
        """
        taken = []
        while self._items:
            item = self._items.pop(0)
            await item.on_consumed()
            self._taken.append(item)
            taken.append(
                user_message(item.text, item.at, sender=item.sender, injected=True)
            )
        return taken

    def committed(self) -> None:
        """Fire the stored hook of every message taken so far."""
        taken, self._taken = self._taken, []
        for item in taken:
            item.on_committed()

    def close(self) -> None:
        """Stop accepting and hand every untaken item back for requeueing."""
        self._open = False
        items, self._items = self._items, []
        for item in items:
            item.on_leftover()
