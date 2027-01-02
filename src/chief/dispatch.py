"""Dispatcher: routes an inbound Message through its session and back out.

styleguide: file-length — one cohesive turn-routing flow (approval/stranger/
command routing plus the turn's own observer-streaming callbacks); the pure
policy frame logic already lives in chief.policy. Splitting scatters one turn.

Inbound order: approval answers are consumed first (a turn blocked on an
approval card would deadlock behind the session lock otherwise); an owner
message sent as an interrupt is offered to the thread's running turn
(``try_inject``) instead of queuing behind it, and ``/stop`` is run from there
at once; strangers
are logged and published to the bus but never run a turn, owner messages go on
the event bus and run a turn, except a finished squad session's thread, which
refuses their text (its commands still run).
``system`` senders (monitor/cron wakes) and ``peer`` ones (the owner's other
sessions) run a turn but are never published — that would let monitors trigger
themselves.

Every completed turn emits one coarse ``tick`` to the observer hub so the
cockpit can watch a thread it isn't tapped into (other tabs' unread/reorder/
snippet); web turns also stream their own ``delta``/``final`` through the web
adapter, so the dispatcher skips only the rich ``final`` for them. Every turn's
``inbound`` streams to its watchers when the turn begins (and an injected
message's or mail's when it is read). A slash command's answer is a ``command``
frame to its watchers on every channel — for web *instead of* a ``final``, so
the client never mistakes it for a streaming reply. A client *tapped into* a
non-web thread
also gets that turn's final and — as the
thread's :class:`~chief.policy.StreamPolicy` allows (resolved once per turn from
the row override or channel default) — its delta / tool-tick / inline
tool-result frames. Via the public ``tapped()``, it also gets an out-of-turn
approval card ``gate_surface`` raises (#267); what becomes of a parked call
arrives through ``deliver_outcome``.

Every message that runs a turn is recorded in flight (``chief.restart.inflight``)
from ``handle`` (or the caller's enqueue) until it is answered, so a process
death can't lose it; ``replay`` and ``hold`` serve the next boot's resume.
Mail from another session or a subagent is a saved row instead: ``wake_mail``
records only that a turn is owed, never the text, so one record at a time can
replay a message (the row, then the started turn's).

Non-owner output rule (PRD #308): a turn in a thread whose surface reaches a
non-owner (``audience`` says no) is *quiet* — no deltas, final text, notice,
error or command reply reaches that adapter, whoever triggered the turn (a
peer, monitor, cron, or the owner typing from the web); its notice goes to the
owner's surfaces instead (``set_owner_notice``), except a compaction notice,
which only the cockpit tap gets. The hub frames still fire, so the cockpit
(always the owner) sees the turn. And only an owner's message ever answers an
approval card.

On the owner's own iMessage threads the model's words are not sent either: only
its ``text_owner`` calls reach the phone. Their frames say ``unsent``. What chief
itself writes (errors, refusals, notices, command answers) still goes out.
"""

import asyncio
import logging
from collections.abc import Awaitable, Callable, Coroutine, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Any, Protocol

from chief.adapters.base import (
    OWNER,
    SYSTEM,
    TURN_SENDERS,
    Adapter,
    Message,
    Requeue,
    is_stop,
)
from chief.agent.inbox import Injected
from chief.agent.manager import SessionManager
from chief.agent.restart_gate import (
    NullTicket,
    RestartAfter,
    RestartBoundary,
    TurnTicket,
)
from chief.agent.session import ChatDeletedError, Session
from chief.agent.text_owner import TEXT_OWNER, TEXTED, only_text_owner
from chief.approvals import ApprovalBroker, refusal_text
from chief.bus import Event, EventBus
from chief.hub import ObserverHub
from chief.peers.envelope import mail_view
from chief.persistence.stopping import end_tasks, finish_tasks
from chief.policy import (
    Audience,
    StreamPolicy,
    delta_frame,
    resolve,
    result_frame,
    thinking_frame,
    tool_frame,
)
from chief.provider.base import ProviderError, ToolCall
from chief.provider.images import GROUP_KEY, MAIL_ID_KEY, SYNTHETIC_KEY
from chief.strangers import StrangerLog


class Tracker(Protocol):
    """The in-flight record (``chief.restart.inflight.InflightLog``)."""

    def track(
        self,
        thread_key: str,
        channel: str,
        sender: str,
        text: str,
        at: float | None = None,
        attachments: tuple[str, ...] = (),
        command: bool = False,
    ) -> TurnTicket:
        """Record a message as in flight until its ticket is done.

        Args:
            thread_key: Thread the message arrived on.
            channel: Channel the message arrived on.
            sender: Who sent it.
            text: The message text.
            at: When it was sent, if known.
            attachments: Paths of attached images.
            command: Whether a slash command rewrote it into this turn.

        Returns:
            The ticket that ends the record.
        """


class CommandRunner(Protocol):
    """Slash-command hook.

    A string answers deterministically, a Message rewrites the turn (skill
    invocation), None means not a command.
    """

    async def run(self, message: Message) -> str | Message | None:
        """Handle a "/command args" message.

        Args:
            message: The inbound message.

        Returns:
            A string answer, a rewritten Message to run as a turn, or None.
        """


logger = logging.getLogger(__name__)

WEB_CHANNEL = "web"
COMPACT_NOTICE = "Compacting before getting back to you\u2026"
# Told when a turn stops: its thread, the text it ended with, and whether it failed.
TurnStopped = Callable[[str, str, bool], Awaitable[None]]
# Told when a turn starts: its thread.
TurnStarted = Callable[[str], Awaitable[None]]
# Told when a turn completes: its thread and the names of its tool calls.
TurnRecorded = Callable[[str, tuple[str, ...]], Awaitable[None]]
# Told when the owner's text is accepted into a thread: its thread and text.
OwnerSaid = Callable[[str, str], Awaitable[None]]


@dataclass(eq=False)
class _Queued:
    """An owner message whose turn waits for its thread; see ``send_now``."""

    message: Message
    ticket: TurnTicket
    waiting: bool = True  # False once a turn has it: its own, or a running one
    accepted: bool = False  # True once ``send_now`` succeeded, even if handed back
    refusal: str | None = None  # why its thread no longer takes the owner's text
    command: bool = False  # a skill a slash command rewrote: not the owner's words

    def begin(self) -> None:
        """Claim the message for its own turn, unless a running turn took it."""
        if not self.waiting:
            raise _TakenError
        if self.refusal:
            raise _RefusedError
        self.waiting = False


class _TakenError(Exception):
    """A queued message already joined the turn it was waiting behind."""


class _RefusedError(Exception):
    """A message refused while a running turn had it came back untaken."""


class Dispatcher:
    """Connects adapters to sessions: one handle() per inbound message."""

    def __init__(
        self,
        manager: SessionManager,
        *,
        bus: EventBus | None = None,
        hub: ObserverHub | None = None,
        approvals: ApprovalBroker | None = None,
        strangers: StrangerLog | None = None,
        restart: RestartBoundary | None = None,
        channel_defaults: dict[str, StreamPolicy] | None = None,
        audience: Audience | None = None,
        inflight: Tracker | None = None,
    ) -> None:
        """Create a dispatcher; every collaborator but the manager is optional.

        Args:
            manager: Owns the sessions that run turns.
            bus: Event bus inbound messages are published to.
            hub: Observer hub for dashboard frames.
            approvals: Broker consulted first for approval answers.
            strangers: Log for messages from non-owners.
            restart: Fires a requested restart after a reply is sent.
            channel_defaults: Per-channel stream policies.
            audience: Tells whether a thread's surface is the owner's; None
                treats every thread as the owner's.
            inflight: Records messages until they are answered.
        """
        self._manager = manager
        self._bus = bus
        self._hub = hub
        self._approvals = approvals
        # What answers beside the turns: refusal notices and ``/stop``.
        self._aside: set[asyncio.Task[None]] = set()
        self._strangers = strangers
        self._restart = restart
        self._channel_defaults = channel_defaults or {}
        self._audience: Audience = audience or (lambda _channel, _thread: True)
        self._adapters: dict[str, Adapter] = {}
        self._commands: CommandRunner | None = None
        self._owner_notice: Callable[[str], Awaitable[None]] | None = None
        self._on_stop: TurnStopped | None = None
        self._on_start: TurnStarted | None = None
        self._on_turn: TurnRecorded | None = None
        self._on_owner: Callable[[str], None] | None = None
        self._on_owner_said: list[OwnerSaid] = []
        self._inflight = inflight
        self._queued: list[_Queued] = []
        # Set by aclose: no new turn starts, and a turn's error is a cancel.
        self._stopping = False
        # The tasks running a turn, and the thread each one serves.
        self._turns: dict[asyncio.Task[Any], str] = {}
        # The tasks holding a message, whether or not its turn has begun.
        self._handling: set[asyncio.Task[Any]] = set()
        # Threads the boot is resuming: new messages wait behind the replay.
        self._held: dict[str, asyncio.Event] = {}

    def set_commands(self, commands: CommandRunner) -> None:
        """Attach the slash-command set (built after the dispatcher exists).

        Args:
            commands: The command runner consulted for every owner message.
        """
        self._commands = commands

    def set_owner_notice(self, notify: Callable[[str], Awaitable[None]]) -> None:
        """Attach where a quiet thread's notice goes instead of its own surface.

        Args:
            notify: Sends one notice to the owner's surfaces.
        """
        self._owner_notice = notify

    def set_on_stop(self, notify: TurnStopped) -> None:
        """Attach the hook told when a turn ends, to tell a squad's leader.

        Args:
            notify: Called with the thread, its final text and whether it failed.
        """
        self._on_stop = notify

    def set_on_start(self, notify: TurnStarted) -> None:
        """Set the callback told when a turn starts.

        Args:
            notify: Called with the thread once its turn is starting.
        """
        self._on_start = notify

    def set_on_turn(self, record: TurnRecorded) -> None:
        """Attach the hook told when a turn completes, to count peer pauses.

        Args:
            record: Called with the thread and the names of the turn's tools.
        """
        self._on_turn = record

    def set_on_owner(self, note: Callable[[str], None]) -> None:
        """Attach the hook told when the owner types into a thread.

        Args:
            note: Called with the thread, for each owner message, injected or not.
        """
        self._on_owner = note

    def set_on_owner_said(self, note: OwnerSaid) -> None:
        """Add a hook told when the owner's text is accepted into a thread.

        Called once per owner text that starts a turn or joins a running one; not
        for a slash command, nor for text that was refused.

        Args:
            note: Called with the thread and the owner's exact text.
        """
        self._on_owner_said.append(note)

    def register(self, adapter: Adapter) -> None:
        """Make an adapter reachable for outbound sends on its channel.

        Args:
            adapter: The adapter, keyed by its ``name``.
        """
        self._adapters[adapter.name] = adapter

    def adapter(self, channel: str) -> Adapter:
        """Look up the adapter serving a channel.

        Args:
            channel: Channel name.

        Returns:
            The registered adapter.

        Raises:
            KeyError: If no adapter is registered for the channel (a wiring bug).
        """
        return self._adapters[channel]

    def routable(self, channel: str) -> bool:
        """Say whether this chief has an adapter that can send on a channel.

        Args:
            channel: Channel name.

        Returns:
            True when an adapter is registered for the channel.
        """
        return channel in self._adapters

    def track(self, message: Message, command: bool = False) -> TurnTicket:
        """Record a message the moment chief holds it.

        A death before it is answered then can't lose it (see
        ``chief.restart.inflight``). A stranger's is not
        recorded: it never runs a turn, so it is never replayed as one.

        Args:
            message: The inbound message.
            command: Whether a slash command rewrote it into this turn.

        Returns:
            The ticket that ends the record; a no-op ticket when none is kept.
        """
        if self._inflight is None or message.sender not in TURN_SENDERS:
            return NullTicket()
        return self._inflight.track(
            message.thread_key,
            message.channel,
            message.sender,
            message.text,
            message.at,
            message.attachments,
            command,
        )

    def hold(self, threads: list[str]) -> None:
        """Queue new messages on these threads behind their boot resume.

        Held until ``release`` (see ``chief.restart.resume``).

        Args:
            threads: Thread keys being resumed.
        """
        for thread in threads:
            self._held.setdefault(thread, asyncio.Event())

    def release(self, thread_key: str) -> None:
        """Let a held thread's queued messages proceed.

        Args:
            thread_key: Thread whose resume has finished.
        """
        if (resumed := self._held.pop(thread_key, None)) is not None:
            resumed.set()

    async def after_resume(self, thread_key: str) -> None:
        """Wait until the boot resume holding a thread has finished with it.

        Returns at once when no resume holds the thread.

        Args:
            thread_key: The thread whose resume to wait for.
        """
        if (resuming := self._held.get(thread_key)) is not None:
            await resuming.wait()

    def resolve_approval(self, message: Message) -> bool:
        """Consume a message as an approval answer if it answers a pending card.

        It answers by replying to the card or by numbering it (``yes 2``);
        ordinary text runs a turn.

        Only the owner answers: a stranger's "yes" on a thread with a pending
        card (theirs, or a group's) is never consumed as an approval. Text typed
        in the web cockpit never answers either, whatever the thread's channel;
        the cockpit has buttons.

        Args:
            message: The inbound message.

        Returns:
            True if it answered a pending card (and must not start a turn).
        """
        # A channel whose per-thread turns run on one serialized worker (iMessage)
        # calls this in its poll/route stage, before enqueuing the row, so the
        # owner's answer bypasses the head-of-line-blocked turn it must unblock
        # (queuing behind it is the approval deadlock).
        if self._approvals is None or message.sender != OWNER or message.from_cockpit:
            return False
        if is_stop(message.text):
            return False  # even as a reply to a card, which it would deny
        # Numbered first: "yes 2" replied to a card must not read as a reason.
        answered = self._approvals.resolve(message.thread_key, message.text) or (
            bool(message.replying_to)
            and self._approvals.answer_card(
                message.thread_key, message.replying_to, message.text
            )
        )
        for card_id in self._approvals.take_refused():
            self._run_aside(
                self.keep_notice(
                    message.channel, message.thread_key, refusal_text(card_id)
                )
            )
        return answered

    def _run_aside(self, work: Coroutine[Any, Any, None]) -> None:
        """Start work that no caller waits for; ``finish`` lets it end."""
        task = asyncio.create_task(work)
        self._aside.add(task)
        task.add_done_callback(self._aside.discard)

    async def try_inject(self, message: Message, requeue: Requeue) -> bool:
        """Offer an owner message to its thread's in-flight turn.

        ``/stop`` is taken and run here, never queued behind the turn it stops.
        Any other message: the agent sees it at the turn's next tool boundary,
        where it streams as an ``inbound`` frame and is published to the bus like
        any owner message.

        Args:
            message: The inbound message.
            requeue: Called with the message and its ticket if the turn finishes
                before taking it, or the squad lookup fails; the caller's normal
                queue path (e.g. the iMessage FIFO) then owns it.

        Returns:
            True if the turn took it (or will hand it back through ``requeue``).
            False if no turn is running, the sender is a stranger, the thread
            is a finished squad session's, or it is another slash command (those
            route through :meth:`handle`).
        """
        if message.sender != OWNER:
            return False
        self._owner_typed(message.thread_key)
        if is_stop(message.text):
            ticket = self.track(message)
            self._run_aside(self.handle(message, fire_restart=False, ticket=ticket))
            return True
        if message.text.startswith("/"):
            return False
        if message.attachments:
            return False  # an injected turn carries text only; queue the photo
        if message.thread_key in self._held:
            return False  # queue behind the boot's replays, never overtake them
        session = self._manager.peek(message.thread_key)
        if session is None or not session.busy:
            return False
        # Waiting in the inbox it is in no transcript yet: recorded until the
        # loop has stored it, or handed back with the message to the caller's queue
        # (a cancelled turn hands it back too, so the record must go along).
        # Before the lookup: the caller may hold the only copy (iMessage's cursor
        # is already past it), so a shutdown during it must not lose the message.
        ticket = self.track(message)
        try:
            refusal = await self._manager.squads.typing_refusal(message.thread_key)
        except Exception:
            logger.exception("squad lookup failed for %s", message.thread_key)
            requeue(message, ticket)
            return True
        if refusal:
            ticket.done()
            return False  # ``handle`` answers with the refusal

        async def consumed() -> None:
            self._inbound(message)
            await self._owner_said(message)
            await self._publish(message)

        def leftover() -> None:
            requeue(message, ticket)  # the queue path now owns the record

        if session.inject(
            Injected(
                message.text,
                consumed,
                leftover,
                message.at,
                on_committed=ticket.done,  # the turn's own record covers it now
                sender=message.sender,
            )
        ):
            return True
        ticket.done()
        return False

    def send_now(self, thread_key: str, text: str) -> bool:
        """Move a queued owner message into the turn it is waiting behind.

        It keeps its place in the queue until the turn takes it, so if the turn
        ends first the message still runs as a turn of its own, or is refused if
        its thread was a finished squad session's when the message arrived.

        Args:
            thread_key: The thread the message waits on.
            text: The message's exact text; the oldest match moves.

        Returns:
            False if no such message is waiting, or no turn can take it.
        """
        session = self._manager.peek(thread_key)
        queued = next(
            (
                q
                for q in self._queued
                if q.waiting
                and not q.refusal
                and q.message.thread_key == thread_key
                and q.message.text == text
            ),
            None,
        )
        if session is None or queued is None:
            return False
        message = queued.message

        async def consumed() -> None:
            self._inbound(message)  # its own ``handle`` publishes it
            await self._owner_said(message, command=queued.command)

        def leftover() -> None:
            queued.waiting = True

        if not session.inject(
            Injected(
                message.text,
                consumed,
                leftover,
                message.at,
                on_committed=queued.ticket.done,
                sender=message.sender,
            )
        ):
            return False
        queued.waiting, queued.accepted = False, True
        return True

    async def aclose(self) -> None:
        """Stop taking turns and cut off the running ones (see ``end_tasks``).

        A turn still running after the limit is logged and left: its record
        stays, so the next boot runs it.
        """
        self._stopping = True
        await end_tasks(self._turns)
        if self._turns:
            threads = ", ".join(sorted(set(self._turns.values())))
            logger.error("turns still running at stop, left for next boot: %s", threads)

    async def finish(self) -> None:
        """End what outlived ``aclose``, before the database closes.

        That is each message still short of its turn, whose record stays for the
        next boot, and the refusal notices and stops, which are let finish. Call it
        once no adapter can bring another message.
        """
        await end_tasks(self._handling)
        await finish_tasks(self._aside)

    @contextmanager
    def _holding(self) -> Iterator[None]:
        """List the current task as holding a message, for ``finish``."""
        task = asyncio.current_task()
        assert task is not None  # a message is always handled inside a task
        nested = task in self._handling
        self._handling.add(task)
        try:
            yield
        finally:
            if not nested:
                self._handling.discard(task)

    async def handle(
        self,
        message: Message,
        *,
        fire_restart: bool = True,
        ticket: TurnTicket | None = None,
    ) -> None:
        """Run one turn for an inbound message and send the reply back.

        A ``restart`` call asks for the exec mid-turn; the execv fires here,
        after the reply is sent, so it's never lost, or once the turn or its send
        has failed. Every outcome but a cancel (the daemon going down) ends the
        message's in-flight record.

        Args:
            message: The inbound message.
            fire_restart: False defers a requested restart to the caller
                (iMessage, which must persist its inbound cursor first, else
                the row re-polls and chief answers twice).
            ticket: The message's in-flight record when the caller made it (the
                iMessage FIFO, at enqueue); otherwise it is recorded here.
        """
        ticket = ticket or self.track(message)
        with self._holding():
            await self._handle(message, ticket, fire_restart)

    async def _handle(
        self, message: Message, ticket: TurnTicket, fire_restart: bool
    ) -> None:
        async with RestartAfter(self._restart if fire_restart else None):
            try:
                if message.sender == OWNER:
                    self._owner_typed(message.thread_key)
                    if message.text.startswith("/"):
                        # A command never reaches the transcript; ordinary
                        # messages mark it there, card answers mark nothing.
                        await self._manager.mark_owner_typed(message.thread_key)
                await self._route(message, ticket)
            except Exception:
                if not self._stopping:
                    ticket.done()
                raise

    async def deliver_outcome(
        self,
        channel: str,
        thread_key: str,
        pairs: list[dict[str, Any]],
        stored: Callable[[], None] | None = None,
    ) -> None:
        """Hand parked calls' outcomes to their thread and run the turn they owe.

        Each pair (a synthetic ``approval_result`` call and its result) is queued
        on the session, then stored once no turn is running; the model
        reads it as a tool result, never as something the owner typed.

        Args:
            channel: The thread's channel.
            thread_key: The thread the parked calls belong to.
            pairs: A synthetic assistant message and its tool result, per call.
            stored: Called once they are stored, for a call this process ran: a
                restart waits for that. None for one the last process left.
        """
        if stored is None:
            # Behind the boot's replays of this thread, as any new message is. A
            # call that just ran can't wait: a replay that asked for a restart ends
            # only once the outcome is stored.
            await self.after_resume(thread_key)
        # Taken before the lookup, so a delete during it is seen.
        message = Message(channel, SYSTEM, thread_key, "")
        # A deleted thread must not come back: its outcome has nowhere to go.
        if await self._manager.channel(thread_key) is None:
            return
        try:
            session = await self._manager.get_or_create(
                thread_key, channel, taken=message.taken
            )
        except ChatDeletedError:
            return
        # Recorded like any message the dispatcher holds, so a death before the
        # turn runs still owes it after the reboot (``replay``).
        ticket = self.track(message)
        # Nothing awaited between the two: a turn that frees the lock takes
        # whatever is queued, and a second delivery then finds nothing to run.
        session.queue_outcome(pairs, stored)
        policy = await self._policy(channel, thread_key)
        for asked in pairs:
            if SYNTHETIC_KEY in asked and (
                frame := tool_frame(
                    policy,
                    thread_key,
                    name=asked[SYNTHETIC_KEY],
                    call_id=asked["tool_calls"][0]["id"],
                )
            ):
                self.tapped(thread_key, frame)
        await self._run_owed(message, ticket, session=session)

    async def record_notice(self, channel: str, thread_key: str, text: str) -> bool:
        """Record a notice from chief in a thread, between its turns.

        Args:
            channel: The thread's channel.
            thread_key: The thread to record the notice in.
            text: The notice's text.

        Returns:
            True once recorded. False when a call or message is still unanswered,
            or the write fails; both are logged, never raised.
        """
        try:
            session = await self._manager.get_or_create(thread_key, channel)
            recorded = await session.record_notice(text)
        except ChatDeletedError:
            logger.info("%s was deleted; the notice is not recorded", thread_key)
            return False
        except Exception:
            logger.exception("could not record a notice in %s", thread_key)
            return False
        if not recorded:
            logger.info(
                "%s has an unanswered call or message; the notice is not recorded",
                thread_key,
            )
        return recorded

    async def post_notice(self, channel: str, thread_key: str, text: str) -> bool:
        """Record a notice from chief in a thread, then send it live, best effort.

        Args:
            channel: The thread's channel.
            thread_key: The thread to post the notice in.
            text: The notice's text.

        Returns:
            True once recorded; a live send that fails is logged only. False when
            it was not recorded (see ``record_notice``), and so not sent.
        """
        if not await self.record_notice(channel, thread_key, text):
            return False
        await self.send_notice(channel, thread_key, text)
        return True

    async def send_notice(self, channel: str, thread_key: str, text: str) -> bool:
        """Send a notice live on its channel; a failed send is logged only.

        Args:
            channel: The thread's channel.
            thread_key: The thread to send the notice to.
            text: The notice's text.

        Returns:
            Whether it was sent.
        """
        try:
            await self.adapter(channel).send(thread_key, text)
        except Exception:
            logger.exception("could not send a notice on %s", channel)
            return False
        return True

    async def keep_notice(self, channel: str, thread_key: str, text: str) -> None:
        """Post a notice, or send it live alone when the thread refuses it.

        Args:
            channel: The thread's channel.
            thread_key: The thread to post the notice in.
            text: The notice's text.
        """
        if not await self.post_notice(channel, thread_key, text):
            await self.send_notice(channel, thread_key, text)

    async def wake_mail(self, channel: str, thread_key: str) -> None:
        """Run a turn on a thread's unread mail; do nothing if it has none.

        A turn reads all the mail there is, so of several wakes the first runs
        and the rest find nothing.

        Args:
            channel: The thread's channel.
            thread_key: The thread to wake.
        """
        if (resuming := self._held.get(thread_key)) is not None:
            await resuming.wait()
        # Taken before the lookup, so a delete during it is seen.
        message = Message(channel, SYSTEM, thread_key, "")
        # Checked before anything touches the thread: a deleted one lost its
        # mail with it, and must not come back.
        if not await self._manager.has_unread_mail(thread_key):
            return
        await self._run_owed(message, self.track(message))

    async def wake_owed(self, channel: str, thread_key: str) -> None:
        """Run the turn a thread's transcript still owes, once its squad resumes.

        Args:
            channel: The thread's channel.
            thread_key: The thread to wake.
        """
        if (resuming := self._held.get(thread_key)) is not None:
            await resuming.wait()
        # Taken before the lookup, so a delete during it is seen.
        message = Message(channel, SYSTEM, thread_key, "")
        # Checked before anything touches the thread: a deleted one must not come
        # back, and a session created for it would recreate it.
        if await self._manager.channel(thread_key) is None:
            return
        await self._run_owed(message, self.track(message), resume=True)

    async def _run_owed(
        self,
        message: Message,
        ticket: TurnTicket,
        session: Session | None = None,
        resume: bool = False,
    ) -> None:
        """Run the turn an outcome or mail is owed, then any restart it left due."""
        async with RestartAfter(self._restart) as restart:
            ran = await self._ended(
                _Queued(message, ticket), outcome=True, resume=resume, session=session
            )
            # With nothing left to run, another turn took it and may still be sending
            # its reply; that turn fires the restart once the reply is out.
            if not ran:
                restart.skip()

    async def replay(
        self, message: Message, ticket: TurnTicket, command: bool = False
    ) -> None:
        """Run a message a death killed (see ``chief.restart.resume``).

        It was approval-checked and published before it was recorded, so
        neither runs again; the command stage does (a queued ``/clear`` is
        recorded before it reaches it).

        Args:
            message: The recorded message.
            ticket: Its in-flight record.
            command: Whether a slash command rewrote it into this turn.
        """
        # No stranger is ever recorded, but a record is a file.
        if message.sender not in TURN_SENDERS:
            logger.warning(
                "not resuming a %r turn on %s", message.sender, message.thread_key
            )
            ticket.done()
            return
        with self._holding():
            await self._replay(message, ticket, command)

    async def _replay(
        self, message: Message, ticket: TurnTicket, command: bool
    ) -> None:
        async with RestartAfter(self._restart):
            if message.sender != OWNER and not message.text:
                # A recorded outcome or mail wake: what it is about is stored (or
                # never was) and the turn it owes never ran; nothing else is ever
                # recorded with no text.
                await self._ended(_Queued(message, ticket), outcome=True, resume=True)
            elif (queued := await self._command(message, ticket, command)) is not None:
                await self._ended(queued)

    async def _route(self, message: Message, ticket: TurnTicket) -> None:
        if self.resolve_approval(message):
            ticket.done()
            return
        if message.sender not in TURN_SENDERS:
            if self._strangers is not None:
                await self._strangers.log(message)
            # Published (never dispatched) so monitors can implement notify
            # policy — e.g. an iMessage whitelist tier — as agent policy.
            await self._publish(message)
            ticket.done()
            return
        # A stop goes ahead of the boot's replays: one may be what it stops.
        resuming = self._held.get(message.thread_key)
        if resuming is not None and not is_stop(message.text):
            await resuming.wait()
        if (queued := await self._command(message, ticket)) is not None:
            await self._ended(queued, publish=message.sender == OWNER)

    async def _command(
        self, message: Message, ticket: TurnTicket, command: bool = False
    ) -> _Queued | None:
        """Run the slash-command stage; None when it answered, refused or dropped."""
        # A message that waited while its chat was deleted: nothing may run for it.
        if self._manager.deleted_since(message.thread_key, message.taken):
            ticket.done()
            return None
        try:
            outcome = await self._commands.run(message) if self._commands else None
        except ChatDeletedError:
            ticket.done()  # deleted under the command: it ends with nothing said
            return None
        if isinstance(outcome, str):
            await self._answer_command(message, outcome)
            ticket.done()
            return None
        queued = _Queued(message, ticket, command=command)
        if outcome is None:
            # Before the lookup's await: ``send_now`` can follow at once.
            self._join(queued)
        # After the commands, which a finished session still takes; a skill is a
        # turn, so it is refused there with the rest of the owner's text.
        if message.sender == OWNER:
            try:
                queued.refusal = await self._manager.squads.typing_refusal(
                    message.thread_key
                )
            except BaseException as exc:
                if not queued.accepted or not isinstance(exc, Exception):
                    self._leave(queued)
                    raise
                # The owner was told it was sent, and the running turn that took it
                # may hand it back, or already has: only its own turn is left then.
                logger.exception("squad lookup failed for %s", message.thread_key)
            # One that a running turn already has is refused only if it comes back.
            if queued.refusal and queued.waiting:
                self._leave(queued)
                await self._refuse(queued)
                ticket.done()
                return None
        # A skill rewrite swaps in a fresh record, so a replay runs the rewritten
        # turn, not the command again.
        if isinstance(outcome, Message):
            queued = _Queued(outcome, self.track(outcome, command=True), command=True)
            ticket.done()
        return queued

    def _join(self, queued: _Queued) -> None:
        """List an owner's message for ``send_now``, once."""
        # An injected turn carries text only, so a photo keeps its place.
        if (
            queued.message.sender == OWNER
            and not queued.message.attachments
            and queued not in self._queued
        ):
            self._queued.append(queued)

    def _leave(self, queued: _Queued) -> None:
        if queued in self._queued:
            self._queued.remove(queued)

    async def _ended(
        self, queued: _Queued, *, publish: bool = False, **turn: Any
    ) -> bool:
        """Run the turn, then end its record; False when there was none to run."""
        if self._stopping:
            return False  # not run: its record stays for the next boot
        self._join(queued)
        task = asyncio.current_task()
        assert task is not None  # a turn always runs inside a task
        self._turns[task] = queued.message.thread_key
        # Ended after the reply is sent, so a death mid-send still wakes the thread.
        try:
            if publish:
                await self._publish(queued.message)
            ran = await self._run_turn(queued, **turn)
        except ChatDeletedError:
            ran = False  # deleted under it: nothing is run or owed
        except Exception:
            if not self._stopping:
                queued.ticket.done()
            raise
        finally:
            self._turns.pop(task, None)
            self._leave(queued)
        queued.ticket.done()
        return ran

    async def _refuse(self, queued: _Queued) -> None:
        await self._answer_command(queued.message, f"not sent: {queued.refusal}")

    async def _answer_command(self, message: Message, answer: str) -> None:
        """Deliver a command's answer or a refusal; never stored, and not a turn."""
        # The origin channel replies, except web (its client gets only a
        # ``command`` frame, so it is never mistaken for a streaming reply) and a
        # quiet non-owner thread (cockpit only). Tapped clients get the frame.
        tk = message.thread_key
        owner_surface = self._audience(message.channel, tk)
        # Empty where what the command did answers for itself, as a stop does.
        if answer and message.channel != WEB_CHANNEL and owner_surface:
            await self.adapter(message.channel).send(tk, answer)
        self.tapped(
            tk,
            {"type": "command", "thread": tk, "command": message.text, "text": answer},
        )

    async def _publish(self, message: Message) -> None:
        if self._bus is None:
            return
        await self._bus.publish(
            Event(
                type="message.inbound",
                channel=message.channel,
                payload={
                    "thread_key": message.thread_key,
                    "sender": message.sender,
                    "text": message.text,
                    # Which record row it is, so monitors read the right one.
                    **(
                        {"store": message.store, "rowid": message.rowid}
                        if message.rowid
                        else {}
                    ),
                },
            )
        )

    async def _policy(self, channel: str, thread_key: str) -> StreamPolicy:
        # It only shapes the live view, so whatever is wrong with it, the turn runs.
        try:
            override = await self._manager.stream_policy(thread_key)
            return resolve(channel, override, self._channel_defaults)
        except Exception:
            logger.exception("could not read the stream policy of %s", thread_key)
            return resolve(channel, None, self._channel_defaults)

    async def _run_turn(
        self,
        queued: _Queued,
        *,
        outcome: bool = False,
        resume: bool = False,
        session: Session | None = None,
    ) -> bool:
        """Run one turn and send its reply; False when nothing was left to run."""
        message, ticket = queued.message, queued.ticket
        adapter = self.adapter(message.channel)
        session = session or await self._manager.get_or_create(
            message.thread_key, message.channel, taken=message.taken
        )
        tk = message.thread_key
        await self._started(tk)
        calls: list[str] = []
        # Absolute: ignores the sender, so owner-from-web is quiet here too.
        quiet = not self._audience(message.channel, tk)
        unsent = only_text_owner(message.channel, tk, self._audience)
        speaks = not quiet and not unsent  # the model's words go out as they come
        mark = {"unsent": True} if unsent else {}
        policy = await self._policy(message.channel, tk)
        # Web turns stream their own delta (adapter); for every other channel
        # tapped() re-checks the live subscription at emit time.
        non_web = message.channel != WEB_CHANNEL

        async def on_begin() -> None:
            # Every channel, web included: the client renders the owner's text
            # from this frame once the turn starts, not optimistically at send.
            if not outcome:
                self._inbound(message)
                await self._owner_said(message, command=queued.command)

        def on_mail(read: dict[str, Any]) -> None:
            frame = {"type": "inbound", "thread": tk, "text": read["content"]}
            if kind := read.get(GROUP_KEY):  # as render_transcript's rows say it
                frame["group"] = kind
            mail = mail_view(read["content"]) if MAIL_ID_KEY in read else None
            if mail:
                frame.update(mail=mail.sender, text=mail.body)
                if mail.notice:
                    frame["notice"] = True
            self.tapped(tk, frame)

        async def on_delta(text: str) -> None:
            if speaks:
                await adapter.send_delta(tk, text)
            if non_web and (frame := delta_frame(policy, tk, text)):
                self.tapped(tk, {**frame, **mark})

        async def on_interim(text: str) -> None:
            # An answer an injected message overtook still reaches the owner
            # (the cockpit only, where the model's words are not sent).
            if speaks:
                await adapter.send(tk, text)
            if non_web:
                self.tapped(tk, {"type": "final", "thread": tk, "text": text, **mark})

        async def on_tool(call: ToolCall) -> None:
            calls.append(call.name)
            # Web turns get tool ticks too — the WebAdapter never emits them.
            if frame := tool_frame(policy, tk, name=call.name, call_id=call.id):
                self.tapped(tk, frame)

        async def on_tool_result(call: ToolCall, result: str) -> None:
            # What the owner was told: shown whatever the policy streams of tools.
            if call.name == TEXT_OWNER and result == TEXTED:
                text = call.arguments["text"]
                self.tapped(
                    tk, {"type": "text", "thread": tk, "call_id": call.id, "text": text}
                )
            if frame := result_frame(policy, tk, call_id=call.id, result=result):
                self.tapped(tk, frame)

        async def on_compact() -> None:
            # The owner is typing in the cockpit when this fires, so a quiet
            # thread's notice goes there alone, never to the owner's phone.
            if quiet:
                self._tap_notice(tk, COMPACT_NOTICE)
            else:
                await adapter.send(tk, COMPACT_NOTICE)

        async def on_reasoning(text: str) -> None:
            # Web turns too: the WebAdapter only carries reply text.
            if frame := thinking_frame(policy, tk, text):
                self.tapped(tk, frame)

        try:
            if outcome:
                result = await session.run_outcome_turn(
                    on_delta,
                    message.sender,
                    # Stored by now; a restart it fires leaves this turn's record
                    # open, so the next boot replays it and answers the outcome.
                    before=self._restart.fire_if_requested if self._restart else None,
                    on_tool=on_tool,
                    on_tool_result=on_tool_result,
                    on_interim=on_interim,
                    on_reasoning=on_reasoning,
                    is_group=message.is_group,
                    ticket=ticket,
                    resume=resume,
                    on_mail=on_mail,
                )
            else:
                result = await session.run_turn(
                    message.text,
                    on_delta,
                    sender=message.sender,
                    on_tool=on_tool,
                    on_tool_result=on_tool_result,
                    on_compact=on_compact if message.sender == OWNER else None,
                    on_begin=on_begin,
                    on_interim=on_interim,
                    on_reasoning=on_reasoning,
                    on_turn=queued.begin,
                    is_group=message.is_group,
                    ticket=ticket,
                    at=message.at,
                    images=message.attachments,
                    on_mail=on_mail,
                )
        except _TakenError:
            return False
        except ChatDeletedError:
            raise  # ``_ended`` drops the turn; not a failure to report
        except _RefusedError:
            await self._refuse(queued)
            return False
        except ProviderError as exc:
            # A backend failure is the owner's to see (e.g. proxy down, bad
            # key): surface its message so it's actionable, not a dead end.
            if self._stopping:
                raise
            logger.exception("turn failed for thread %s", tk)
            await self._stopped(tk, f"error: {exc}", True)
            await self._reply(adapter, message, f"error: {exc}", quiet)
            return True
        except Exception:
            # Any other failure may carry internals — keep the generic text.
            if self._stopping:
                raise
            logger.exception("turn failed for thread %s", tk)
            generic = "error: something went wrong running that turn"
            await self._stopped(tk, generic, True)
            await self._reply(adapter, message, generic, quiet)
            return True
        if result is None:  # an earlier turn already took the outcomes or mail
            return False
        await self._stopped(tk, result.text, False)
        if not quiet and (speaks or result.from_host):
            await adapter.send(tk, result.text)
        self._turn_end(message, result.text, unsent and not result.from_host)
        await self._turned(tk, tuple(calls))
        if result.notice and not quiet:
            await adapter.send(tk, result.notice)
        elif result.notice:
            # Every notice is the owner's, and a quiet thread can't carry it.
            if self._owner_notice is not None:
                await self._owner_notice(f"thread {tk}: {result.notice}")
            self._tap_notice(tk, result.notice)
        return True

    async def _started(self, thread_key: str) -> None:
        if self._on_start is None:
            return
        try:
            await self._on_start(thread_key)
        except Exception:
            logger.exception("could not report that %s started", thread_key)

    async def _stopped(self, thread_key: str, text: str, failed: bool) -> None:
        if self._on_stop is None:
            return
        try:
            await self._on_stop(thread_key, text, failed)
        except Exception:
            # The turn's own reply still goes out; only what its leader hears is lost.
            logger.exception("could not report that %s stopped", thread_key)

    async def _owner_said(self, message: Message, command: bool = False) -> None:
        if message.sender != OWNER or command:
            return
        for note in self._on_owner_said:
            try:
                await note(message.thread_key, message.text)
            except Exception:
                # The owner's text is already in the turn; only this note is lost.
                logger.exception(
                    "could not note the owner's text to %s", message.thread_key
                )

    def _owner_typed(self, thread_key: str) -> None:
        if self._on_owner is not None:
            self._on_owner(thread_key)

    async def _turned(self, thread_key: str, tools: tuple[str, ...]) -> None:
        if self._on_turn is None:
            return
        try:
            await self._on_turn(thread_key, tools)
        except Exception:
            # The turn already happened; only its peer count is lost.
            logger.exception("could not count the turn of %s", thread_key)

    async def _reply(
        self, adapter: Adapter, message: Message, text: str, quiet: bool
    ) -> None:
        if not quiet:
            await adapter.send(message.thread_key, text)
        self._turn_end(message, text)

    def _tap_notice(self, thread_key: str, text: str) -> None:
        """Show a notice to the cockpit when its owner has the thread open."""
        self.tapped(thread_key, {"type": "final", "thread": thread_key, "text": text})

    def _inbound(self, message: Message) -> None:
        tk = message.thread_key
        self.tapped(tk, {"type": "inbound", "thread": tk, "text": message.text})

    def tapped(self, thread_key: str, frame: dict[str, object]) -> None:
        """Deliver a rich frame only if a client is tapped into the thread.

        Args:
            thread_key: Thread the frame belongs to.
            frame: The frame to deliver.
        """
        if self._hub is not None and self._hub.is_watched(thread_key):
            self._hub.to_watchers(thread_key, frame)

    def _turn_end(self, message: Message, reply: str, unsent: bool = False) -> None:
        # Every completed turn emits the coarse tick; only non-web threads also
        # get the tapped rich `final` (web turns stream theirs via WebAdapter).
        if self._hub is None:
            return
        tk = message.thread_key
        if message.channel != WEB_CHANNEL:
            mark = {"unsent": True} if unsent else {}
            self.tapped(tk, {"type": "final", "thread": tk, "text": reply, **mark})
        self._hub.tick(tk, message.channel)
