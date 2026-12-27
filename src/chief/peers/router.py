"""PeerRouter: resolve a ``send_msg`` target, apply scope rules, audit, deliver.

(PRD #308.)

A message to a session is saved as a ``peer_messages`` row before anything is
woken, so a process death loses none. The receiver's running turn is told
through its inbox (``agent/inbox.py``) and reads it at its next tool step; an
idle receiver, or one whose turn ended first, is woken with a system-sender
turn that reads everything unread, and so is every thread with unread mail at
boot (:meth:`PeerRouter.wake_unread`). A message to a subagent stays in memory,
as the subagent does. The wake is a tracked background task, never awaited
inline: inline would stall the sender's tool call for the receiver's whole
turn, and deadlock outright on a message to a thread whose own lock the sender
holds. A squad's member may message only its squad, and only its leader is
reachable from outside (``chief.squads.view``). A receiver keeps its own
authority — the header only says who sent the message — and its turn's output
follows the non-owner rule like any other turn's.
"""

import asyncio
import time
from collections.abc import Awaitable, Callable
from typing import Protocol

from chief.adapters.base import PEER, SYSTEM
from chief.agent.manager import SessionManager
from chief.audit import AuditLog
from chief.peers.envelope import PeerMessage, new_id, render, session_label
from chief.peers.loopguard import LOOP_WARNING, PairCounter
from chief.persistence.models import PeerMessageRow
from chief.persistence.store import MessageStore
from chief.policy import Audience
from chief.provider.base import ToolCall
from chief.tools import ToolContext

SUBAGENT_PREFIX = "sub:"

# (channel, thread): run a turn on the thread's unread mail, if it has any.
WakeMail = Callable[[str, str], Awaitable[None]]


async def _reaches_only_owner(
    store: MessageStore, audience: Audience, thread: str
) -> bool:
    # Fails closed: a thread with no row is not the owner's.
    channel = await store.channel(thread)
    return channel is not None and audience(channel, thread)


async def between_owner_threads(
    store: MessageStore, audience: Audience, call: ToolCall, context: ToolContext
) -> bool:
    """Report whether a call messages one of the owner's sessions from another.

    Args:
        store: Resolves a thread's channel.
        audience: Tells whether a thread's surface reaches only the owner.
        call: The tool call.
        context: Where it was made; a subagent's thread is its parent's.

    Returns:
        True for a ``send_msg`` whose two threads both reach only the owner.
    """
    if call.name != "send_msg":
        return False
    to = call.arguments.get("to")
    if not to and context.subagent is not None:
        to = context.thread_key  # the parent, a subagent's default target
    # A message to a subagent extends its brief, so it is judged as the spawn
    # was. Told by prefix, as ``send`` routes: a session row can bear any name.
    if not isinstance(to, str) or to.startswith(SUBAGENT_PREFIX):
        return False
    return await _reaches_only_owner(
        store, audience, context.thread_key
    ) and await _reaches_only_owner(store, audience, to)


class Run(Protocol):
    """The slice of a live subagent run the router routes by."""

    id: str
    parent_key: str


class Subagents(Protocol):
    """The subagent pool as the router sees it (late-bound: built after)."""

    def get(self, run_id: str) -> Run | None:
        """Look up a live subagent run by id."""
        ...

    def deliver(self, run_id: str, text: str) -> None:
        """Hand text to a live subagent."""
        ...

    async def report_to_parent(
        self, run_id: str, message: PeerMessage, warning: str | None
    ) -> None:
        """Send a subagent's message to its parent, with any loop warning."""
        ...


class PeerRouter:
    """Routes peer messages between sessions and to/from subagents."""

    def __init__(
        self,
        manager: SessionManager,
        store: MessageStore,
        audit: AuditLog,
        wake: WakeMail,
        counter: PairCounter,
        audience: Audience | None = None,
    ) -> None:
        """Wire the router to the services it routes through.

        Args:
            manager: Finds a receiver's live session.
            store: Resolves a thread's channel and holds the saved messages.
            audit: Records who messaged whom.
            wake: Runs a turn on an idle receiver's unread mail.
            counter: Counts messages per pair for the loop warning.
            audience: Tells whether a thread's surface reaches only the owner;
                None treats every sender as the owner.
        """
        self._audience = audience
        self._manager = manager
        self._store = store
        self._audit = audit
        self._wake = wake
        self._counter = counter
        self._tasks: set[asyncio.Future[None]] = set()
        self._closed = False
        self.pool: Subagents | None = None

    async def send(
        self, sender: str, to: str, text: str, reply_to: str | None = None
    ) -> str:
        """Handle a session's ``send_msg`` call.

        Args:
            sender: The calling session's thread_key.
            to: Target thread_key, or the id of a subagent the sender spawned.
            text: The message body.
            reply_to: Id of the message this answers, if any.

        Returns:
            The tool result: ``sent <id> …``, or an ``error: …`` string on
            refusal.
        """
        if to == sender:
            return "error: you can't send a message to yourself"
        if to.startswith(SUBAGENT_PREFIX):
            pool = self.pool
            run = pool.get(to) if pool is not None else None
            if pool is None or run is None or run.parent_key != sender:
                return f"error: no live subagent of yours named '{to}'"
            message, warning, rendered = self._envelope(sender, to, text, reply_to)
            pool.deliver(to, rendered)
            return self._sent(message, warning)
        channel = await self._store.channel(to)
        if channel is None:
            return (
                f"error: no such session '{to}' — use the thread_key from "
                "`session action=list`"
            )
        if problem := await self._manager.squads.reach_problem(sender, to):
            return f"error: {problem}"
        own = await self._owner_thread(sender)
        message, warning, rendered = self._envelope(
            sender, to, text, reply_to, untrusted=not own
        )
        await self.deliver(message, channel, rendered, PEER if own else SYSTEM)
        return self._sent(message, warning)

    async def send_from_subagent(
        self, run_id: str, to: str | None, text: str, reply_to: str | None = None
    ) -> str:
        """Handle a subagent's ``send_msg``, which may only go to its parent.

        Args:
            run_id: The calling subagent's run id.
            to: Target; must be the parent (the default) when given.
            text: The message body.
            reply_to: Id of the message this answers, if any.

        Returns:
            The tool result: ``sent <id> …``, or an ``error: …`` string on
            refusal.
        """
        run = self.pool.get(run_id) if self.pool is not None else None
        if run is None or self.pool is None:
            return "error: this subagent is no longer running"
        if to and to != run.parent_key:
            return (
                f"error: a subagent can only message its parent "
                f"('{run.parent_key}'), not '{to}'"
            )
        message = PeerMessage(new_id(), run_id, run.parent_key, text, reply_to)
        warning = self._note(message)
        await self.pool.report_to_parent(run_id, message, warning)
        return self._sent(message, warning)

    async def deliver(
        self,
        message: PeerMessage,
        channel: str,
        rendered: str,
        sender_label: str = SYSTEM,
    ) -> None:
        """Save a message to a session, then tell its running turn or wake it.

        Args:
            message: The message; its ``to`` is the receiving thread.
            channel: The receiver's channel.
            rendered: The enveloped text the receiver reads.
            sender_label: Who the receiver's transcript says it is from:
                ``PEER`` only for a session whose surface reaches only the owner.
        """
        await self._store.save_mail(
            PeerMessageRow(
                id=message.id,
                sender=message.sender,
                recipient=message.to,
                text=rendered,
                reply_to=message.reply_to,
                sender_label=sender_label,
                created_at=time.time(),
            )
        )

        def wake() -> None:
            self._wake_later(channel, message.to)

        # Nothing awaited from here on: a turn that closes its inbox either hands
        # the message back to ``wake`` or refuses it, so one of the two runs.
        session = self._manager.peek(message.to)
        if session is None or not session.offer_mail(message.id, wake):
            wake()

    async def wake_unread(self) -> None:
        """Wake every session with unread mail (once, at boot)."""
        for thread_key, channel in await self._store.unread_threads():
            self._wake_later(channel, thread_key)

    def _wake_later(self, channel: str, thread_key: str) -> None:
        """Wake a receiver as a tracked background task."""
        if self._closed:  # going down: the next boot wakes it
            return
        task = asyncio.ensure_future(self._wake(channel, thread_key))
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    async def aclose(self) -> None:
        """Cancel wakes still in flight and start no more (daemon shutdown)."""
        self._closed = True
        for task in list(self._tasks):
            task.cancel()
        await asyncio.gather(*self._tasks, return_exceptions=True)

    async def _owner_thread(self, thread: str) -> bool:
        """Report whether a thread's surface reaches only the owner."""
        if self._audience is None:
            return True
        return await _reaches_only_owner(self._store, self._audience, thread)

    def _envelope(
        self,
        sender: str,
        to: str,
        text: str,
        reply_to: str | None,
        untrusted: bool = False,
    ) -> tuple[PeerMessage, str | None, str]:
        message = PeerMessage(new_id(), sender, to, text, reply_to)
        warning = self._note(message)
        label = session_label(sender)
        return message, warning, render(message, label, warning, untrusted)

    def _note(self, message: PeerMessage) -> str | None:
        warn = self._counter.note(message.sender, message.to)
        # Who talked to whom, never what: transcripts hold the content.
        self._audit.record(
            "peer_message",
            id=message.id,
            sender=message.sender,
            to=message.to,
            reply_to=message.reply_to,
        )
        return LOOP_WARNING if warn else None

    @staticmethod
    def _sent(message: PeerMessage, warning: str | None) -> str:
        result = f"sent {message.id} to {message.to}"
        return f"{result}\n{warning}" if warning else result
