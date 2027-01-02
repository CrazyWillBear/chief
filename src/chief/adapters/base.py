"""The adapter interface.

Channels are dumb pipes: deliver inbound Messages, expose send. Nothing
channel-specific lives outside the adapter itself.
"""

import time
from abc import ABC, abstractmethod
from collections.abc import Awaitable, Callable, Coroutine
from dataclasses import dataclass, field
from typing import Any

from chief.agent.restart_gate import TurnTicket
from chief.persistence.models import PEER as PEER


@dataclass(frozen=True)
class Message:
    """One inbound message from a channel.

    ``at`` is when the message arrived (epoch seconds): the time its transcript
    stamp names, however long its turn then waits behind others. It defaults to
    when the message is built; a channel that knows better passes it (iMessage,
    for a row sent while chief was down). A replay carries the original; it is
    not part of a message's identity. ``attachments`` are stashed photo paths.
    ``store``/``rowid`` say which record row it came from (iMessage), so a
    monitor reads its thread from that record and finds the event exactly.
    ``is_group`` is whether the channel knows the chat is a group (True), a
    one-to-one chat (False), or cannot tell (None, the default).
    ``from_cockpit`` marks text typed in the web cockpit, which never answers an
    approval card (the cockpit has buttons). ``replying_to`` is the text of
    chief's own message (a card) that this one reacts or threaded-replies to;
    only iMessage sets it. ``taken`` is when chief got hold of it, on the monotonic
    clock: a chat deleted since takes nothing from it.
    """

    channel: str
    sender: str
    thread_key: str
    text: str
    attachments: tuple[str, ...] = ()
    at: float = field(default_factory=time.time, compare=False)
    store: str = field(default="", compare=False)
    rowid: int = field(default=0, compare=False)
    is_group: bool | None = field(default=None, compare=False)
    from_cockpit: bool = field(default=False, compare=False)
    replying_to: str = field(default="", compare=False)
    # Not ``at``: that is the channel's time, and a phone's clock can run behind.
    taken: float = field(default_factory=time.monotonic, compare=False)


# The senders that run a turn: the owner; chief's own wakes (monitor, cron,
# resume) and mail that may carry an outsider's words; and the owner's other
# sessions. Only the owner's messages are published to the bus or answer a card:
# ``peer`` means "not an outsider", never the owner's authority.
OWNER = "owner"
SYSTEM = "system"
TURN_SENDERS = (OWNER, SYSTEM, PEER)
# The label of saved mail from whoever directs the receiving session (its squad's
# leader, its proxy, or a session the owner verified). It runs no turn itself: the
# wake that reads the mail is ``system``.
LEAD = "lead"

# Hands one message to chief to run: the dispatcher's ``handle``, or a wake.
HandleMessage = Callable[[Message], Coroutine[Any, Any, None]]


# ``Dispatcher.try_inject``: offer a message to its thread's running turn, with
# the caller's own queue path to hand it back through if the turn ends first —
# along with its in-flight record, which the queue path must keep alive.
Requeue = Callable[[Message, TurnTicket], None]
Inject = Callable[[Message, Requeue], Awaitable[bool]]

# ``Dispatcher.send_now``: move a queued message, named by its thread and text,
# into the turn it is waiting behind.
SendNow = Callable[[str, str], bool]


def is_stop(text: str) -> bool:
    """Whether a message is ``/stop``, which never waits behind a running turn."""
    return text.partition(" ")[0] == "/stop"


class Adapter(ABC):
    """A channel endpoint.

    Subclasses deliver inbound Messages to the dispatcher callback they were
    constructed with.
    """

    name: str

    @abstractmethod
    async def start(self) -> None:
        """Begin accepting inbound traffic."""

    @abstractmethod
    async def stop(self) -> None:
        """Stop accepting traffic and release resources."""

    @abstractmethod
    async def send(self, thread_key: str, text: str) -> None:
        """Deliver the final reply for a thread."""

    async def send_delta(self, thread_key: str, text: str) -> None:  # noqa: B027
        """Stream a partial reply chunk; channels without streaming ignore it.

        Deliberately a no-op default, not abstract: most channels don't stream.
        """
