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
holds. Any session may reach a squad's member; the member may reach outside its
squad only to answer a session that messaged it (``chief.squads.view``). A
receiver keeps its own authority — the header only says who sent the message —
and its turn's output follows the non-owner rule like any other turn's.
"""

import asyncio
from collections.abc import Awaitable, Callable, Sequence
from typing import Protocol

from chief.adapters.base import LEAD, OWNER, PEER, SYSTEM
from chief.agent.manager import SessionManager
from chief.audit import AuditLog
from chief.peers.envelope import (
    CHIEF,
    PeerMessage,
    addressing_of,
    direct_row,
    is_reply_id,
    mail_row,
    new_id,
    render,
    session_label,
)
from chief.peers.loopguard import LOOP_WARNING, PairCounter
from chief.peers.pauses import Pauses
from chief.peers.trust import SUBAGENT_PREFIX, label_for
from chief.peers.wake_limit import WakeLimit
from chief.persistence.models import Base, DirectRow, mail_author
from chief.persistence.stopping import end_tasks
from chief.persistence.store import MessageStore
from chief.policy import Audience
from chief.recipients import Recipients

REPLY_REFUSED = "error: reply_to must be the id of a message, like m-0a1b2c3d"

# (channel, thread): run a turn on the thread's unread mail, if it has any.
WakeMail = Callable[[str, str], Awaitable[None]]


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
        pauses: Pauses,
        audience: Audience,
        wakes_per_hour: int,
    ) -> None:
        """Wire the router to the services it routes through.

        Args:
            manager: Finds a receiver's live session.
            store: Resolves a thread's channel and holds the saved messages.
            audit: Records who messaged whom.
            wake: Runs a turn on an idle receiver's unread mail.
            counter: Counts a session's messages to its own subagents, for the
                loop warning.
            pauses: Pauses a pair of sessions that messages each other idly.
            audience: Tells whether a thread's surface reaches only the owner.
            wakes_per_hour: Wakes a squad member whose chat has others in it may
                make of its leader in an hour; more of its mail waits.
        """
        self._audience = audience
        self._manager = manager
        self._store = store
        self._audit = audit
        self._wake = wake
        self._counter = counter
        self._pauses = pauses
        self.wake_limit = WakeLimit(
            store, manager, wakes_per_hour, self._tell, pauses.paused
        )
        manager.set_on_mail_drained(self.wake_limit.drained)
        self._tasks: set[asyncio.Task[None]] = set()
        self._closed = False
        self.pool: Subagents | None = None

    async def send(
        self,
        sender: str,
        recipients: Recipients,
        text: str,
        reply_to: str | None = None,
        tell_on_stop: bool = False,
    ) -> str:
        """Handle a session's ``send_msg`` call.

        Each session it goes to gets its own copy, named in the header with the
        ``to`` and ``cc`` it went to. A ``bcc`` copy says it was blind, and no
        other copy names it.

        Args:
            sender: The calling session's thread_key.
            recipients: Who it goes to, from :func:`recipients_of`.
            text: The message body.
            reply_to: Id of the message this answers, if any.
            tell_on_stop: Whether each recipient's stop is to be told back to the
                sender, once.

        Returns:
            The tool result: ``sent <id> …``, or an ``error: …`` string on
            refusal. Nothing is sent unless every session can be reached.
        """
        reply_to = reply_to or None  # a blank one a model filled in is no reply
        if not is_reply_id(reply_to):
            return REPLY_REFUSED
        targets = recipients.threads
        if sender in targets:
            return "error: you can't send a message to yourself"
        if tell_on_stop and any(t.startswith(SUBAGENT_PREFIX) for t in targets):
            return (
                "error: a subagent's result comes back to you anyway; it can't be "
                "told on stop"
            )
        if any(t.startswith(SUBAGENT_PREFIX) for t in targets):
            if len(targets) > 1:
                return "error: a message to a subagent can't be copied to anyone else"
            to = targets[0]
            pool = self.pool
            run = pool.get(to) if pool is not None else None
            if pool is None or run is None or run.parent_key != sender:
                return f"error: no live subagent of yours named '{to}'"
            message = PeerMessage(new_id(), sender, to, text, reply_to)
            warning = self._note(message)
            rendered = self._envelope(message, False, warning, subagent=True)
            pool.deliver(to, rendered)
            return self._sent(message, warning)
        # Held from the reach check to the save: a squad change in between would
        # let through what it has just forbidden.
        async with self._manager.squads.holding():
            return await self._send_across(
                sender, recipients, text, reply_to, tell_on_stop
            )

    async def _send_across(
        self,
        sender: str,
        recipients: Recipients,
        text: str,
        reply_to: str | None,
        tell_on_stop: bool,
    ) -> str:
        """Check, save and wake a send between sessions, squads held still."""
        targets = recipients.threads
        channels: list[str] = []
        for thread in targets:
            channel = await self._store.channel(thread)
            answering = await self._store.messaged(thread, sender)
            problem = await self._manager.squads.message_problem(
                sender, thread, answering=answering
            )
            # A cut-off sender is refused first: "no such session" would tell it
            # which names exist.
            if problem and (channel or self._manager.squads.cut_off(sender)):
                named = f"{thread}: " if len(targets) > 1 else ""
                return f"error: {named}{problem}"
            if channel is None:
                return (
                    f"error: no such session '{thread}' — use the thread_key from "
                    "`session action=list`"
                )
            channels.append(channel)
        shared = new_id()
        copies: list[tuple[PeerMessage, str, str, str, bool]] = []
        for index, (thread, channel) in enumerate(zip(targets, channels, strict=True)):
            copy_id = f"{shared}.{index}" if len(targets) > 1 else None
            message = PeerMessage(
                shared,
                sender,
                thread,
                text,
                reply_to,
                copy_id=copy_id,
                tell_on_stop=tell_on_stop,
            )
            label = await self.label(sender, thread)
            rendered = self._envelope(
                message,
                label == LEAD,
                untrusted=label == SYSTEM,
                addressing=(
                    ""  # a cut-off member learns of no one else it went to
                    if self._manager.squads.cut_off(thread)
                    else addressing_of(
                        recipients, blind=thread not in recipients.visible
                    )
                ),
            )
            paused = self._pauses.paused(sender, thread)
            copies.append((message, channel, rendered, label, paused))
        untrusted = any(label == SYSTEM for _, _, _, label, _ in copies)
        notes = await self._manager.squads.outside_notes(
            sender, targets, recipients.visible, text, untrusted=untrusted
        )
        rows: list[Base] = [
            mail_row(m, rendered, label) for m, _, rendered, label, _ in copies
        ]
        note_label = SYSTEM if untrusted else PEER
        rows.extend(mail_row(n, render(n, CHIEF), note_label, note=True) for n in notes)
        squad_keys = await self._manager.squads.squad_keys_of(sender, *targets)
        rows.extend(
            direct_row(shared, sender, recipients, text, key) for key in squad_keys
        )
        members = {
            thread: await self._limit_member(sender, thread) for thread in targets
        }
        # All or nothing: nothing is recorded or woken unless every row is saved.
        await self._store.save_mails(rows)
        sent: list[str] = []
        kept: list[str] = []
        for message, channel, _, _, paused in copies:
            self._record(message)
            self._pauses.sent(sender, message.to)
            if not paused:
                self._tell(channel, message.to, message.row_id, members[message.to])
                sent.append(message.to)
            else:
                kept.append(
                    f"kept {shared} for {message.to}, not delivered: you and it are "
                    "paused until the owner resumes you. Carry on without waiting "
                    "for an answer."
                )
        report = [f"sent {shared} to {', '.join(sent)}"] if sent else []
        return "\n".join(report + kept)

    async def direct_log(
        self, squad_key: str, limit: int
    ) -> tuple[list[DirectRow], bool]:
        """Read a squad's newest logged sends, for the owner's page.

        Args:
            squad_key: The squad's key.
            limit: How many sends to return at most; at least 1.
        """
        return await self._store.direct_log(squad_key, limit)

    async def label(self, sender: str, to: str) -> str:
        """Say who a session's words to another are stored as coming from.

        Args:
            sender: The sending session.
            to: The receiving session.

        Returns:
            The sender label (see :func:`chief.peers.trust.label_for`).
        """
        return await label_for(
            self._store, self._audience, self._manager.squads, sender, to
        )

    async def announce(
        self,
        sender: str,
        post_id: str,
        to: Sequence[str],
        readers: Sequence[str] = (),
    ) -> list[str]:
        """Tell or wake each session a stored post or message is meant to wake.

        Args:
            sender: Who posted, for the audit log; the owner for an owner post.
            post_id: The post's id.
            to: The sessions' thread keys.
            readers: Others who may read it: told only while working, never woken.

        Returns:
            The sessions that were not woken, each being paused with the sender.
        """
        for thread_key in readers:
            if (session := self._manager.peek(thread_key)) is not None:
                session.note_context()
        kept: list[str] = []
        for thread_key in to:
            # No text: a post is stored already.
            self._record(PeerMessage(post_id, sender, thread_key, ""))
            if sender == OWNER:
                self._pauses.owner_spoke(thread_key)
            else:
                self._pauses.sent(sender, thread_key)
                if self._pauses.paused(sender, thread_key):
                    kept.append(thread_key)
                    continue
            channel = await self._store.channel(thread_key)
            if channel is not None:
                member = await self._limit_member(sender, thread_key)
                self._tell(channel, thread_key, post_id, member)
        return kept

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
        reply_to = reply_to or None  # a blank one a model filled in is no reply
        if not is_reply_id(reply_to):
            return REPLY_REFUSED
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
        *,
        wake: bool = True,
    ) -> None:
        """Save a message to a session, then tell its running turn or wake it.

        Args:
            message: The message; its ``to`` is the receiving thread.
            channel: The receiver's channel.
            rendered: The enveloped text the receiver reads.
            sender_label: Who the receiver's transcript says it is from:
                from :func:`chief.peers.trust.label_for` for a session.
            wake: False keeps the message for the receiver's next wake, without
                telling or waking it now (a paused pair).
        """
        member = await self._limit_member(message.sender, message.to)
        await self._store.save_mail(mail_row(message, rendered, sender_label))
        if wake:
            self._tell(channel, message.to, message.row_id, member)

    async def leave_note(self, note: PeerMessage) -> None:
        """Save a note for a leader: read at its next turn, waking nothing.

        Args:
            note: The note; its ``to`` is the leader's thread.
        """
        await self._store.save_mail(
            mail_row(note, render(note, CHIEF), PEER, note=True)
        )

    async def resume(self, a: str, b: str) -> str:
        """Lift a pause on a pair and wake both sessions for the mail kept meanwhile.

        Args:
            a: One session's thread key.
            b: The other session's thread key.

        Returns:
            The reply for the owner.
        """
        if not self._pauses.resume(a, b):
            return f"error: {a} and {b} are not paused"
        for thread_key in (a, b):
            channel = await self._store.channel(thread_key)
            if channel is not None:
                self.wake_later(channel, thread_key)
        return f"resumed {a} and {b}"

    def paused_pairs(self) -> list[tuple[str, str]]:
        """Every pair paused now, each as its two thread keys in sorted order."""
        return self._pauses.paused_pairs()

    async def _limit_member(self, sender: str, thread_key: str) -> str | None:
        """The member whose wakes of a receiver are limited, None when none are.

        Callers resolve it before saving, so no yield falls between a save and a tell.
        """
        if not await self._manager.squads.limits_wake(sender, thread_key):
            return None
        return mail_author(sender)

    def _tell(
        self, channel: str, thread_key: str, mail_id: str, member: str | None = None
    ) -> None:
        """Note a stored message with the receiver's running turn, or wake it.

        A ``member``'s mail does either only while the wake limit admits it. A running
        turn still reads refused mail after its next tool batch.
        """
        session = self._manager.peek(thread_key)
        # The running turn may have read it between its save and this call.
        if session is not None and mail_id in session.mail_read:
            return
        if member is not None and not self.wake_limit.admit(member, thread_key):
            if session is not None:
                session.note_context()
            return
        run = self._wake if member is None else self._admitted_wake(member)

        def wake() -> None:
            self.wake_later(channel, thread_key, run)

        # Never awaits: a turn that closes its inbox either hands the message
        # back to ``wake`` or refuses it, so one of the two runs.
        if session is None or not session.offer_mail(mail_id, wake):
            wake()

    def _admitted_wake(self, member: str) -> WakeMail:
        """The wake of a receiver whose limit admitted ``member``'s mail."""

        async def wake(channel: str, thread_key: str) -> None:
            try:
                await self._wake(channel, thread_key)
            finally:
                self.wake_limit.ended(thread_key, member)

        return wake

    async def wake_unread(self) -> None:
        """Wake every session with unread mail (once, at boot)."""
        for thread_key, channel in await self._store.unread_threads():
            self.wake_later(channel, thread_key)

    def wake_later(
        self, channel: str, thread_key: str, wake: WakeMail | None = None
    ) -> None:
        """Run a wake (the router's mail wake by default) as a tracked task."""
        if self._closed:  # going down: the next boot wakes it
            return
        task = asyncio.ensure_future((wake or self._wake)(channel, thread_key))
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    def start(self) -> None:
        """Start the timer that releases the mail the wake limit held."""
        self.wake_limit.start()

    async def aclose(self) -> None:
        """Cancel wakes still in flight and start no more (daemon shutdown)."""
        self._closed = True
        await self.wake_limit.stop()
        await end_tasks(self._tasks)

    @staticmethod
    def _envelope(
        message: PeerMessage,
        lead: bool,
        warning: str | None = None,
        untrusted: bool = False,
        subagent: bool = False,
        addressing: str = "",
    ) -> str:
        label = session_label(message.sender, lead)
        if subagent:
            answer = (
                "If it needs an answer before you finish, use send_msg to "
                f"{message.sender} with reply_to {message.id}; your final text "
                "reaches it anyway."
            )
        else:
            answer = (
                f"If it needs an answer, use send_msg to {message.sender} with "
                f"reply_to {message.id}; it can't see a normal reply."
            )
        return render(message, label, warning, untrusted, answer, addressing=addressing)

    def _record(self, message: PeerMessage) -> None:
        # Who talked to whom, never what: transcripts hold the content.
        self._audit.record(
            "peer_message",
            id=message.id,
            sender=message.sender,
            to=message.to,
            reply_to=message.reply_to,
        )

    def _note(self, message: PeerMessage) -> str | None:
        """Count a message between a session and its own subagent: the warning."""
        warn = self._counter.note(message.sender, message.to)
        self._record(message)
        return LOOP_WARNING if warn else None

    @staticmethod
    def _sent(message: PeerMessage, warning: str | None = None) -> str:
        result = f"sent {message.id} to {message.to}"
        return f"{result}\n{warning}" if warning else result
