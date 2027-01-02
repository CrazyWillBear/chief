"""Per-thread session: serial turn queue over a persisted transcript.

styleguide: file-length — one cohesive Session class (turn queue, budget,
compaction, prompt assembly); splitting it would scatter one lifecycle.

The system prompt is injected at call time rather than stored, so prompt
edits apply to existing threads on the next turn. The budget is checked
before each turn; each model call's cost is recorded as it lands.
"""

import asyncio
import logging
import time
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager, nullcontext
from dataclasses import replace
from datetime import UTC, datetime
from functools import partial
from typing import Any

from chief.agent.activity import Activity, read_activity, typed_by_owner
from chief.agent.compaction import (
    BACKOFF,
    Compactor,
    CompactResult,
    Limit,
    Room,
    Shortened,
    announce,
    estimate_tokens,
)
from chief.agent.compaction_note import CompactionError
from chief.agent.context_parts import context_parts, static_overhead
from chief.agent.inbox import (
    AsMessages,
    Inbox,
    Injected,
    OnInterim,
    OnMail,
    WokenBy,
    one_each,
)
from chief.agent.loop import OnTool, OnToolResult, run_turn
from chief.agent.model_call import OnDelta, OnUsage, assistant_message
from chief.agent.model_defaults import ModelDefaults
from chief.agent.prompt import (
    INSTRUCTIONS_PATH,
    SOUL_PATH,
    join_system,
    read_owner_file,
    system_sections,
)
from chief.agent.reply_reminder import TALK, Reply
from chief.agent.restart_gate import NullGate, RestartGate, TurnTicket
from chief.agent.stoppable import STOPPED_TEXT, Stoppable, Stopped
from chief.agent.timestamps import tool_message, user_message
from chief.agent.turn_budget import (
    BUDGET_STOP_TEXT,
    SpendStop,
    refuse_over_budget,
    settle_budget,
)
from chief.agent.turn_lock import TurnLock
from chief.budget import Budget, BudgetState, BudgetStatus
from chief.hooks import (
    HookRegistry,
    TurnContext,
    assemble_hook_messages,
    run_post_turn,
    tool_screener,
)
from chief.hooks.context import TurnResult
from chief.hooks.messages import HookMessages
from chief.persistence.store import MessageStore
from chief.provider.base import (
    Completion,
    Provider,
    ToolCall,
    Usage,
    for_model,
    is_note,
)
from chief.provider.images import HOOK_KEY, INJECTED_KEY, NOTICE_KEY, TASKS_KEY
from chief.provider.markers import unstreamed
from chief.skills import LOAD_SKILL
from chief.tools import ToolDispatcher

logger = logging.getLogger(__name__)


# The answer a tool call gets when its turn is cut off before the result is kept.
INTERRUPTED_RESULT = (
    "error: interrupted before this tool call finished; it may or may not have "
    "taken effect, so check before repeating it"
)

# Added to it for a ``shell`` call the owner's stop left open.
STOPPED_SHELL = (
    ". If the command had started, the stop ended its shell too: background jobs "
    "are gone, and the directory and variables are reset."
)


async def _never_stopped() -> str | None:
    """Give no reason to hold the thread (the default)."""
    return None


async def _never_charged(woken_by: WokenBy) -> str | None:
    """Charge the thread's calls to no squad (the default)."""
    return None


def _owes_reply(messages: list[dict[str, Any]]) -> bool:
    """Whether the transcript ends on a message no turn has answered."""
    # A preserved hook block is saved after the pair, before the reply.
    kept = [m for m in messages if not m.get(HOOK_KEY)]
    return bool(kept) and kept[-1]["role"] != "assistant"


def unanswered_calls(history: list[dict[str, Any]]) -> list[Any]:
    """List the tool calls of the last call message that have no result yet.

    Args:
        history: The thread's wire messages, oldest first.

    Returns:
        The unanswered calls; empty when every call has its result.
    """
    # Find the last assistant tool_calls message by role, not tail position:
    # a parallel call can crash after only some results land, tailing on a
    # tool-role message.
    last_call = None
    for m in history:
        if m.get("role") == "assistant" and m.get("tool_calls"):
            last_call = m
    if last_call is None:
        return []
    calls = last_call.get("tool_calls") or []
    seen = {m.get("tool_call_id") for m in history if m.get("role") == "tool"}
    return [call for call in calls if call.get("id") not in seen]


def _unsaved_blocks(tasks: str, hooks: dict[str, Any] | None) -> list[dict[str, Any]]:
    """The messages sent before a turn and never saved: open tasks, then hooks."""
    unsaved = []
    if tasks:
        unsaved.append(
            {
                "role": "user",
                "content": tasks,
                INJECTED_KEY: True,
                HOOK_KEY: True,
                TASKS_KEY: True,
            }
        )
    if hooks is not None:
        unsaved.append(hooks)
    return unsaved


class ChatDeletedError(Exception):
    """The chat was deleted, so nothing meant for it may run or be stored."""


class Session:
    """One conversation thread, whose turns run strictly one at a time."""

    def __init__(
        self,
        *,
        thread_key: str,
        provider: Provider,
        tools: ToolDispatcher,
        store: MessageStore,
        model: str | None,
        profile: str | None = None,
        system_prompt: str,
        history: list[dict[str, Any]],
        turn_semaphore: asyncio.Semaphore,
        budget: Budget | None = None,
        compactor: Compactor | None = None,
        limit_reader: Callable[[], int | float | None] | None = None,
        restart_gate: RestartGate | None = None,
        origin_channel: str | None = None,
        owner_only: bool = False,
        soul_reader: Callable[[], str] | None = None,
        instructions_reader: Callable[[], str] | None = None,
        skills_reader: Callable[[], str] | None = None,
        session_instructions_reader: Callable[[], str] | None = None,
        session_instructions_path: str | None = None,
        squad_instructions_reader: Callable[[], Awaitable[str]] | None = None,
        hooks: HookRegistry | None = None,
        hooks_timeout_seconds: float = 10.0,
        effort: str | None = None,
        on_turn_end: Callable[[str], Awaitable[object]] | None = None,
        defaults: ModelDefaults | None = None,
        settings_problem: Callable[[], str | None] | None = None,
        clear_effort: Callable[[], None] | None = None,
        standing_reader: Callable[[], Awaitable[str]] | None = None,
        tasks_reader: Callable[[], Awaitable[str]] | None = None,
        member_slot: Callable[[], Awaitable[asyncio.Semaphore | None]] | None = None,
        stop_text: Callable[[], Awaitable[str | None]] | None = None,
        charged_to: Callable[[WokenBy], Awaitable[str | None]] | None = None,
        on_activity: Callable[[], None] | None = None,
        on_busy: Callable[[], None] | None = None,
        reply: Reply | None = None,
        mail_messages: AsMessages = one_each,
        on_mail_drained: Callable[[], None] | None = None,
        setup_note: Callable[[], Awaitable[str]] | None = None,
    ) -> None:
        """Build a session over an already-loaded history.

        Args:
            thread_key: Key of the thread this session serves.
            provider: Model provider.
            tools: Dispatcher that runs tool calls.
            store: Persisted transcripts.
            model: The thread's model override, None to follow the default;
                settable later via ``model_override``.
            profile: The model profile the chat picked, None for the default one.
            effort: The thread's ``/effort`` level, None for the default;
                settable later via ``effort``.
            system_prompt: Base system prompt, injected at call time.
            history: Loaded transcript; extended in place.
            turn_semaphore: Shared cap on turns running at once.
            budget: Spend budget, checked before each turn; each model call's
                cost is recorded as it lands.
            compactor: Compacts long transcripts, if any.
            limit_reader: Returns the chat's own compaction limit, or
                None to use the default; read fresh each time it is needed.
            restart_gate: Brackets turns for restarts.
            origin_channel: Channel the thread came from.
            owner_only: Whether nobody but the owner reads the thread; without it
                only context hooks registered for other people run.
            soul_reader: Returns the soul text, read fresh each turn. Defaults
                to ``data/memory/Soul.md``.
            instructions_reader: Returns the instructions text, read fresh each
                turn. Defaults to ``data/memory/Instructions.md``.
            skills_reader: Returns the skills index for the ``<skills>``
                section; empty by default.
            session_instructions_reader: Returns this session's own
                ``Instructions.md`` text for its ``<session_instructions>``
                section, read fresh each turn; empty by default.
            session_instructions_path: Where this session's ``Instructions.md``
                lives, named to the agent in the base prompt so it knows where
                to write; no line is added when None.
            squad_instructions_reader: Returns the squad's Instructions.md text
                for its ``<squad_instructions>`` section, read fresh each turn;
                None for a session that is in no squad.
            hooks: Hook registry run around turns, if any.
            hooks_timeout_seconds: Time limit for each hook.
            on_turn_end: Given the thread key after every turn, failed ones
                included.
            defaults: The model and effort of a thread with none of its own,
                and the model for an exhausted budget (without one it refuses
                the turn), read on each turn so a change applies at once.
            settings_problem: Returns a pending settings-file problem to tell
                the owner about (once), or None.
            clear_effort: Removes the thread's stored effort (a refused level).
            standing_reader: Returns what the prompt says of how the thread
                reaches the owner and of its squad, read once as a turn starts.
            tasks_reader: Returns the thread's open squad tasks, sent just before
                the turn and never saved, so the system prompt stays the same.
            member_slot: Returns the cap a squad member's turns run under, in
                place of ``turn_semaphore``; None for every other thread.
            stop_text: Returns why the thread takes no model call, or None when
                it may (``SquadLink.stop_text``). Checked before each turn and
                before each model call.
            charged_to: Returns the squad a model call is charged to, given
                each sender of the mail that opened the turn, with the squad key
                that mail carries: the squad's key, its outside key for a chat
                with others, or None for none.
                Asked at each call, so a session that joins or leaves is charged
                from then on.
            on_activity: Called whenever the session starts or ends a turn or a
                tool call, or a turn has read mail, so a page showing it can be
                refreshed.
            on_busy: Called whenever the turn lock is taken or let go (turns,
                compaction, clear), so a status page can show it is working,
                and once ``turn_id`` names a new turn.
            reply: The tool that alone reaches the owner on this thread, so the
                loop reminds a silent turn; None where the turn's text does.
            mail_messages: Builds the user messages the thread's unread mail is
                read as; one per message by default.
            on_mail_drained: Called each time a turn has read all of its unread mail.
            setup_note: Told of each message the owner writes here; returns the
                first-chat setup text its turn's prompt gets, if any.
        """
        self.thread_key = thread_key
        self.model_override = model
        self.profile = profile
        self._defaults = defaults
        self._settings_problem = settings_problem
        self._clear_effort = clear_effort
        self._read_standing = standing_reader
        self._read_tasks = tasks_reader
        self._stop_text = stop_text or _never_stopped
        self._charged_to = charged_to or _never_charged
        self.effort = effort
        self._reply = reply
        self._provider = provider
        self._tools = tools
        self._store = store
        self._system_prompt = system_prompt
        self._on_busy = on_busy or (lambda: None)
        self._lock = TurnLock(self._on_busy)
        self._semaphore = turn_semaphore
        self._member_slot = member_slot
        # The tool the running call is in, for the squad view; None between calls.
        self.current_tool: str | None = None
        # Wall-clock stamps the quiet check reads (#475): when output last arrived,
        # when work last began (a turn, or a non-talk tool), whether the owner's text
        # was the last to give work (see typed_by_owner), and whether one is running.
        self._seen_at: float | None = None
        self._worked_at: float | None = None
        self._typed = False
        self._running = False
        self._budget = budget
        self._compactor = compactor
        self._limit_reader = limit_reader or (lambda: None)
        self._gate: RestartGate = restart_gate or NullGate()
        self._origin_channel = origin_channel
        self._owner_only = owner_only
        self._read_soul = soul_reader or partial(read_owner_file, SOUL_PATH)
        self._read_instructions = instructions_reader or partial(
            read_owner_file, INSTRUCTIONS_PATH
        )
        self._read_skills = skills_reader or (lambda: "")
        self._read_session_instructions = session_instructions_reader or (lambda: "")
        self._session_instructions_path = session_instructions_path
        self._read_squad_instructions = squad_instructions_reader
        self._setup_note = setup_note
        self._hooks = hooks
        self._hooks_timeout_seconds = hooks_timeout_seconds
        self._on_turn_end = on_turn_end
        self._on_activity = on_activity or (lambda: None)
        # Set while a forced compaction holds the lock, so a message that queues
        # behind it can be told why it waits.
        self._compacting = False
        self._inbox = Inbox(
            partial(store.unread_mail, thread_key),
            mail_messages,
            self._on_activity,
            on_mail_drained or (lambda: None),
        )
        # Closed approval cards' messages, each with what to call once it is stored.
        self._outcomes: list[
            tuple[list[dict[str, Any]], Callable[[], None] | None]
        ] = []
        self._storing = asyncio.Lock()  # held while outcomes are stored
        # Set once their own turn failed to store them: they wait for any next turn.
        self._outcomes_stranded = False
        # Set while the lock's holder waits to begin its turn, behind a restart or
        # the cap: the transcript is still free to take an outcome.
        self._not_begun = False
        self._deleted = False
        # The running turn or forced compaction, for ``stop_turn``; None between.
        self._stoppable: Stoppable | None = None
        self.restart(history)

    def retire(self) -> None:
        """End the session of a deleted chat: whoever still holds it gets nothing.

        A later chat of the same name gets a session of its own.
        """
        self._deleted = True

    def restart(self, history: list[dict[str, Any]]) -> None:
        """Start the conversation over, forgetting what its turns so far taught.

        The caller holds ``lock``, unless the session is new.

        Args:
            history: The transcript to go on from; extended in place.
        """
        self._messages = history
        self._outcome_owed = False  # whether a stored outcome waits for a turn
        self._typed = typed_by_owner(history)
        # Set by the first turn that works; until then each turn starts again.
        self._session_started = False
        self._start_saved = False  # a saved session_start block is in history
        # The prompt the last turn ran under; a compaction request reuses it so
        # it shares the thread's cached prefix.
        self._last_system: str | None = None
        # The last turn's unsaved hook blocks, kept to be measured: running the
        # hooks again would use up what they say only once.
        self._sent_hooks: dict[str, Any] | None = None
        # Likewise its first-chat setup text: asking again counts as a message.
        self._sent_note = ""
        # Threshold compactions to skip after one failed (see _maybe_compact).
        self._compact_backoff = 0
        # Tokens sent besides the transcript (system prompt, tool specs, hook
        # context). Seeded from static text, then calibrated after each turn
        # against the provider's exact reported prompt size.
        self._overhead = self._static_overhead()

    @property
    def model(self) -> str:
        """The model calls use: the thread's override, else its profile's."""
        if self._defaults is None:
            if self.model_override is None:
                raise RuntimeError("session has neither a model override nor a default")
            return self.model_override
        return self._defaults.model_of(
            self.thread_key, self.profile, self.model_override
        )

    async def turn_model(self) -> tuple[str | None, BudgetStatus | None]:
        """Say what a turn would run on now, with the budget that says so.

        Returns:
            The model, or None where a spent budget refuses the turn; and the
            budget's status, if there is a budget.
        """
        status = await self._budget.status() if self._budget else None
        if status is None or status.state is not BudgetState.EXHAUSTED:
            return self.model, status
        return (self._defaults.over_budget_model() if self._defaults else None), status

    @property
    def busy(self) -> bool:
        """Whether a turn is in flight (the lock is held for all of ``run_turn``)."""
        return self._lock.locked()

    @property
    def mail_read(self) -> frozenset[str]:
        """The ids of the mail and posts the running turn has read; empty when idle."""
        return self._inbox.read_ids()

    @property
    def lock(self) -> asyncio.Lock:
        """The per-turn lock; a wipe holds it so no turn starts mid-write."""
        return self._lock

    def inject(self, item: Injected) -> bool:
        """Offer an owner message to the in-flight turn.

        It is seen at the turn's next tool boundary, or handed back via
        ``item.on_leftover``.

        Args:
            item: The message to offer.

        Returns:
            False when no turn is running, else True.
        """
        if self._setup_note is not None and item.sender == "owner":
            note, consumed = self._setup_note, item.on_consumed

            async def counted() -> None:
                await consumed()
                await note()  # one of the messages setup lasts for

            item = replace(item, on_consumed=counted)
        return self._inbox.offer(item)

    @property
    def turn_id(self) -> str | None:
        """Names the running turn, or forced compaction; None between."""
        return self._stoppable.id if self._stoppable else None

    async def stop_turn(self, turn_id: str | None = None) -> bool:
        """Stop the running turn, or forced compaction, at once.

        What the turn did stays, a cut-off tool call gets
        ``INTERRUPTED_RESULT``, and the transcript says the owner stopped it.

        Args:
            turn_id: Stop only the turn of this ``turn_id``; None stops whatever
                runs.

        Returns:
            False when nothing was running that could still be stopped.
        """
        running = self._stoppable
        if running is None or turn_id not in (None, running.id):
            return False
        return await running.stop()

    def offer_mail(self, mail_id: str, on_leftover: Callable[[], None]) -> bool:
        """Tell the in-flight turn a saved message is waiting for it.

        It reads the message at its next tool boundary.

        Args:
            mail_id: The saved message's id.
            on_leftover: Fired if the turn ends without reading it.

        Returns:
            False when no turn is running, else True.
        """
        return self._inbox.offer_mail(mail_id, on_leftover)

    def note_context(self) -> None:
        """Have the in-flight turn, if any, read a post not meant to wake it."""
        self._inbox.note_context()

    async def run_turn(
        self,
        user_text: str,
        on_delta: OnDelta,
        sender: str,
        on_tool: OnTool | None = None,
        on_tool_result: OnToolResult | None = None,
        on_compact: Callable[[], Awaitable[None]] | None = None,
        on_begin: Callable[[], Awaitable[None]] | None = None,
        on_interim: OnInterim | None = None,
        on_reasoning: OnDelta | None = None,
        on_turn: Callable[[], None] | None = None,
        ticket: TurnTicket | None = None,
        at: float | None = None,
        images: tuple[str, ...] = (),
        is_group: bool | None = None,
        on_mail: OnMail | None = None,
    ) -> TurnResult:
        """Queue one user turn and run it once it holds the thread.

        It also reads the thread's unread mail, after the user's message.

        Args:
            user_text: The user's message.
            on_delta: Receives streamed answer text.
            sender: Who is speaking (``"owner"``, ``"system"``, or a stranger
                id), carried to the context hooks so private-data hooks can
                gate on it, and stored on the message (``SENDER_KEY``). No
                default: the most trusted value must never be the implicit one.
            on_tool: Fires as each tool call starts.
            on_tool_result: Fires after each tool result lands.
            on_compact: Awaited once just before a compaction actually runs.
            on_begin: Fires once the turn holds the thread: the moment its user
                text becomes the conversation's next message, not when it was
                queued.
            on_interim: Delivers an answer an injected message overtook (see
                :func:`chief.agent.loop.run_turn`).
            on_reasoning: Streams the model's thinking, display only.
            on_turn: Called when the message reaches the front of the thread's
                queue, before anything runs; raising gives the turn up.
            ticket: The message's in-flight record; the caller owns and ends
                it, the session only marks it started once the text is stored.
            at: When the text arrived (epoch seconds; now by default). The
                message is stamped with it, however long the turn waited, and
                with when it was read too if the wait passed
                ``BACKLOG_SECONDS``.
            images: Photo paths the turn carries (``provider.images``).
            is_group: Whether the channel knows this is a group chat (None when
                unknown), carried to the context hooks.
            on_mail: Given each user message the turn reads its mail as.

        Returns:
            The turn's result, once the model finishes its reply.
        """
        if self._compacting:
            await announce(on_compact)
        # The per-thread lock is taken before the global semaphore so queued
        # turns on one busy thread can't starve every concurrency slot.
        async with self._next_turn():
            if on_turn is not None:
                on_turn()
            await self._try_store_outcomes()
            return await self._admitted(
                lambda: [user_message(user_text, at, images, sender)],
                user_text,
                on_delta,
                sender,
                on_tool,
                on_tool_result,
                on_compact,
                on_begin,
                on_interim,
                on_reasoning,
                ticket,
                is_group,
                on_mail,
            )

    @asynccontextmanager
    async def _next_turn(self) -> AsyncIterator[None]:
        """Hold the thread for one turn, which begins once it is admitted."""
        async with self._lock:
            # Looked at under the lock, which a delete holds while it runs.
            if self._deleted:
                raise ChatDeletedError(self.thread_key)
            self._not_begun = True
            try:
                yield
            finally:
                self._not_begun = False
                # An outcome stored ahead of this turn is written without the lock.
                async with self._storing:
                    pass

    def queue_outcome(
        self,
        messages: list[dict[str, Any]],
        stored: Callable[[], None] | None = None,
    ) -> None:
        """Hold a closed card's outcome messages for the thread's next turn.

        Args:
            messages: The synthetic assistant call and the tool result answering
                it, appended whole once no turn is running.
            stored: Called once they are in the stored transcript.
        """
        self._outcomes.append((messages, stored))
        self._outcomes_stranded = False

    @property
    def outcome_queued(self) -> bool:
        """Whether a closed card's outcome is waiting for a turn that is on its way."""
        waiting = bool(self._outcomes) and not self._outcomes_stranded
        return waiting or self._outcome_owed

    async def _store_outcomes(self) -> None:
        """Store the queued outcomes; the caller knows that no turn is running."""
        async with self._storing:
            queued = list(self._outcomes)
            if not queued:
                return
            # Answer a cut-off call first, or the pair lands ahead of it.
            await self._repair_unanswered()
            await self._commit([m for messages, _ in queued for m in messages])
            # Only now: after a failed write the next turn stores them.
            del self._outcomes[: len(queued)]
            self._outcome_owed = True
            for _, stored in queued:
                if stored is not None:
                    stored()

    async def _store_own_outcomes(self) -> None:
        """Store the queued outcomes for the turn they are owed, or fail it."""
        try:
            await self._store_outcomes()
        except Exception:
            self._outcomes_stranded = True
            raise

    async def _try_store_outcomes(self) -> None:
        """Store the queued outcomes; a failure only logs, never costs a turn."""
        try:
            await self._store_outcomes()
        except Exception:
            logger.exception("could not store outcomes on %s yet", self.thread_key)

    async def run_outcome_turn(
        self,
        on_delta: OnDelta,
        sender: str,
        *,
        before: Callable[[], Awaitable[None]] | None = None,
        on_tool: OnTool | None = None,
        on_tool_result: OnToolResult | None = None,
        on_interim: OnInterim | None = None,
        on_reasoning: OnDelta | None = None,
        is_group: bool | None = None,
        ticket: TurnTicket | None = None,
        resume: bool = False,
        on_mail: OnMail | None = None,
    ) -> TurnResult | None:
        """Run the turn a thread's queued outcomes or unread mail are owed.

        No one typed anything: the outcomes are appended first, then the turn
        runs on them and on all unread mail. The messages land between turns,
        never inside a tool round.

        Args:
            on_delta: Receives streamed answer text.
            sender: Who the turn is attributed to, for the context hooks.
            before: Awaited once the outcomes are stored, before the turn is
                admitted (a pending restart fires here).
            on_tool: Fires as each tool call starts.
            on_tool_result: Fires after each tool result lands.
            on_interim: Delivers an answer an injected message overtook.
            on_reasoning: Streams the model's thinking, display only.
            is_group: Whether the channel knows this is a group chat.
            ticket: The turn's in-flight record, marked started with the turn.
            resume: A boot's replay or a squad's resume: with nothing queued,
                run the turn a transcript still owes because its last message
                was never answered.
            on_mail: Given each user message the turn reads its mail as.

        Returns:
            The turn's result, or None when an earlier turn already took the
            queued outcomes and the mail (and, on resume, nothing is left
            unanswered).
        """
        if self._not_begun:
            # The turn ahead may wait for a restart, which waits for this outcome.
            await self._store_own_outcomes()
        async with self._next_turn():
            await self._store_own_outcomes()
            mail_opens = False
            if not (self._outcome_owed or (resume and _owes_reply(self._messages))):
                if not await self._store.owes_wake(self.thread_key):
                    return None
                mail_opens = True
            # Mail stays unread until the turn is admitted, so a pending restart
            # just holds it there, like any turn: firing here would not wait for
            # the reply another turn is still sending.
            if before is not None and not mail_opens:
                try:
                    await before()
                except Exception:
                    # Chief goes on, so the outcome is still to be read.
                    logger.exception("a restart due on %s failed", self.thread_key)
            return await self._admitted(
                list,
                "",
                on_delta,
                sender,
                on_tool,
                on_tool_result,
                None,
                None,
                on_interim,
                on_reasoning,
                ticket,
                is_group,
                on_mail,
                mail_opens,
            )

    async def _admitted(
        self,
        opening: Callable[[], list[dict[str, Any]]],
        user_text: str,
        on_delta: OnDelta,
        sender: str,
        on_tool: OnTool | None,
        on_tool_result: OnToolResult | None,
        on_compact: Callable[[], Awaitable[None]] | None,
        on_begin: Callable[[], Awaitable[None]] | None,
        on_interim: OnInterim | None,
        on_reasoning: OnDelta | None,
        ticket: TurnTicket | None,
        is_group: bool | None,
        on_mail: OnMail | None,
        mail_opens: bool = False,
    ) -> TurnResult:
        """Run one turn that holds the thread's lock, once the cap admits it."""
        # The per-thread lock is taken before the global semaphore so queued
        # turns on one busy thread can't starve every concurrency slot.
        slot = (await self._member_slot() if self._member_slot else None) or (
            self._semaphore
        )
        stoppable = self._begin_stoppable(lambda: self._inbox.handing_over)
        held = entered = False

        # Each flag is set in the step itself, so no cancel can fall between.
        async def take_slot() -> None:
            nonlocal held
            await slot.acquire()
            held = True

        async def enter() -> None:
            nonlocal entered
            await self._gate.enter_turn()
            entered = True

        try:
            # Held new turns wait here while a restart drains; active ones
            # are tracked so the restart waits for this turn to commit. The
            # restart itself fires at the outermost boundary (dispatcher /
            # imessage poll) once the reply — and the inbound cursor — are
            # durable too, never here where the reply is still un-sent.
            # A stop ends either wait, and the turn goes on only to record it.
            if await stoppable.allows(take_slot()):
                await stoppable.allows(enter())
            self._inbox.open(on_mail)
            try:
                self._not_begun = False
                # Again: it waits for an outcome that is being stored right now.
                await self._try_store_outcomes()
                self._outcome_owed = False
                self._on_activity()
                self._running = True
                self._stamp(work=True)
                if on_begin is not None:
                    await on_begin()
                messages = opening()
                mail = await self._inbox.take_mail()
                woken_by = (
                    self._inbox.mail_from() if mail and mail_opens else frozenset()
                )
                if mail and mail_opens:
                    del mail[0][INJECTED_KEY]
                    user_text = "\n\n".join(m["content"] for m in mail)
                return await self._one_turn(
                    [*messages, *mail],
                    user_text,
                    on_delta,
                    sender,
                    on_tool,
                    on_tool_result,
                    on_compact,
                    on_interim,
                    on_reasoning,
                    ticket,
                    is_group,
                    woken_by,
                )
            finally:
                self._running = False
                self.current_tool = None
                try:
                    self._inbox.close()
                finally:
                    if entered:
                        self._gate.leave_turn()
                    self._on_activity()
                    # Last, so a cancelled stamp can't strand the gate.
                    await self._stamp_turn_end()
                    await self._record_change()
        finally:
            self._stoppable = None
            if held:
                slot.release()

    def _begin_stoppable(
        self, handing_over: Callable[[], bool] = lambda: False
    ) -> Stoppable:
        """Make the running turn one that can be stopped, and say it has its id."""
        self._stoppable = Stoppable(handing_over)
        self._on_busy()
        return self._stoppable

    async def _stamp_turn_end(self) -> None:
        """Restart the thread's idle timer; a failure only logs, never costs a reply."""
        try:
            await self._store.mark_turn_ended(self.thread_key, datetime.now(UTC))
        except Exception:
            logger.exception("could not record a turn's end on %s", self.thread_key)

    async def _record_change(self) -> None:
        """Run the turn-end hook; a failure only logs, never costs a reply."""
        if self._on_turn_end is None:
            return
        try:
            await self._on_turn_end(self.thread_key)
        except Exception:
            logger.exception("turn-end hook failed on %s", self.thread_key)

    async def _one_turn(
        self,
        opening: list[dict[str, Any]],
        user_text: str,
        on_delta: OnDelta,
        sender: str,
        on_tool: OnTool | None,
        on_tool_result: OnToolResult | None,
        on_compact: Callable[[], Awaitable[None]] | None,
        on_interim: OnInterim | None,
        on_reasoning: OnDelta | None,
        ticket: TurnTicket | None,
        is_group: bool | None,
        woken_by: WokenBy,
    ) -> TurnResult:
        self._typed = typed_by_owner(opening, self._typed)
        await self._repair_unanswered()
        # A stopped squad's member keeps its message for after /squad resume:
        # stored and marked read, no model call, no hooks or compaction.
        if held := await self._stop_text():
            if opening:
                await self._commit(opening)
            if ticket is not None:
                ticket.started()
            return TurnResult(text=held, from_host=True)
        model, status = await self.turn_model()
        if model is None:
            assert status is not None  # only a spent budget refuses
            return await refuse_over_budget(self._commit, opening, status)
        spend = SpendStop(status)
        on_usage = self._on_usage(spend, woken_by)
        stoppable = self._stoppable
        assert stoppable is not None  # set by ``_admitted``
        try:
            await stoppable.run(self._maybe_compact(on_usage, on_compact))
            turn = self._turn_context(user_text, sender, is_group)
            system, tasks, hooks = await stoppable.run(self._prepare(turn))
        except Stopped:
            return await self._record_stop(opening, "", ticket, status, spend.usage)
        # Preserved hook output is a real transcript message, saved just before
        # the user turn on the same turn; the unsaved blocks never are.
        saved = [hooks.saved] if hooks.saved is not None else []
        persisted = [*saved, *opening]
        # The opening messages (the user turn) are persisted up front — before
        # the model even starts — so they're never lost to a mid-turn crash; the
        # assistant/tool messages the loop produces persist as they land
        # (`_live_append`), not batched at the end, so a thread viewed mid-turn
        # shows real progress instead of nothing (#261's pending tool-call state
        # depends on this).
        if persisted:
            await self._store.append(self.thread_key, persisted)
        self._start_saved = self._start_saved or hooks.saved_start
        if ticket is not None:
            ticket.started()  # a cut-off turn is now woken, not replayed
            # At once, so a death while the stop runs can't bring the turn back.
            stoppable.on_stop = ticket.done
        # The unsaved blocks sit just before the user turn: the baseline is
        # taken after the opening, so neither path below that slices new
        # messages off it can capture one, and run_turn only appends, so each
        # keeps its index for every model call of the turn.
        self._sent_hooks = hooks.ephemeral
        unsaved = _unsaved_blocks(tasks, hooks.ephemeral)
        transcript = [
            {"role": "system", "content": system},
            *self._messages,
            *saved,
            *unsaved,
            *opening,
        ]
        baseline = len(transcript)
        self._messages.extend(persisted)
        # The messages this turn adds as it goes; a shortening moves them.
        appended: list[dict[str, Any]] = []
        # Where this turn starts, for the pre_tool hooks: its first opening
        # message, or the outcome or resumed message before it and its hook blocks.
        start = baseline - len(opening)
        if not opening or opening[0].get(INJECTED_KEY):
            start -= 1
            while transcript[start].get(HOOK_KEY):
                start -= 1

        async def stop() -> bool:
            if stoppable.asked or spend.stop():
                return True
            return await self._stop_text() is not None

        # The text of the reply being written, which a stop keeps.
        writing: list[str] = []
        streamed = self._streamed(on_delta)

        async def keep_delta(text: str) -> None:
            writing.append(text)
            await streamed(text)

        async def commit(message: dict[str, Any]) -> None:
            writing.clear()
            appended.append(message)
            await self._live_append(message)

        # How many of the thread's messages, counted from its end, the unsaved
        # blocks go before and the turn starts at. Both grow as the turn does,
        # and a shortening, which keeps the end, doesn't change them.
        after_unsaved = len(opening)
        before_end = baseline - start
        if start < baseline - len(opening) - len(unsaved):
            before_end -= len(unsaved)

        async def shorten(sent: list[dict[str, Any]], start: int) -> int | None:
            in_turn = before_end + len(appended)
            if not await self._shorten_refused(
                model, system, in_turn, on_usage, on_compact
            ):
                return None
            rebuilt = [sent[0], *self._messages]
            end = len(rebuilt)
            # The whole turn was kept, so this is past a note that leads the thread.
            at = end - after_unsaved - len(appended)
            start = max(1, end - before_end - len(appended))
            rebuilt[at:at] = unsaved
            sent[:] = rebuilt
            return start + len(unsaved) if start >= at else start

        async def answer() -> TurnResult:
            result = await run_turn(
                provider=self._provider,
                model=model,
                messages=transcript,
                start=start,
                tools=self._tools,
                on_delta=keep_delta,
                post_tool=tool_screener(
                    self._hooks, self._hooks_timeout_seconds, logger
                ),
                on_commit=commit,
                shorten=shorten,
                on_tool=self._tool_started(on_tool),
                on_tool_result=self._tool_ended(on_tool_result),
                injections=self._inbox,
                on_interim=on_interim,
                on_reasoning=self._streamed(on_reasoning),
                # Not output for the page: only moves the quiet check's stamp.
                on_progress=self._stamp,
                stop=stop,
                before_tool=stoppable.check,
                on_usage=on_usage,
                effort=self._effort_on(model),
                undelivered=unstreamed(self._origin_channel),
                reply=self._reply,
            )
            last = appended[-1] if appended else {}
            answered = last.get("role") == "assistant" and not last.get("tool_calls")
            # Here, in the step a stop cancels: no stop can come after it unseen.
            stoppable.finish(answered=answered)
            return result

        try:
            result = await stoppable.run(answer())
        except Stopped:
            return await self._record_stop(
                [], "".join(writing), ticket, status, spend.usage
            )
        self._session_started = True
        if spend.stop() and not result.text:
            result = replace(result, text=BUDGET_STOP_TEXT, from_host=True)
        elif not result.text and (held := await self._stop_text()):
            result = replace(result, text=held, from_host=True)
        new_messages = [*persisted, *appended]
        if result.last_prompt_tokens:
            # That prompt carried everything but the reply it produced.
            sent = estimate_tokens(self._messages[:-1])
            self._overhead = max(0, result.last_prompt_tokens - sent)
        if self._hooks is not None:
            await run_post_turn(
                self._hooks.post_turn(),
                result,
                for_model(new_messages),
                self._hooks_timeout_seconds,
                logger,
            )
        result = await settle_budget(self._budget, result, status)
        return await self._settle_sampling(result, model)

    async def _prepare(self, turn: TurnContext) -> tuple[str, str, HookMessages]:
        """Build what a turn sends besides the transcript: prompt, tasks, hooks."""
        # adapters.base.OWNER is not imported here (cycle).
        note = ""
        if self._setup_note is not None and turn.sender == "owner":
            note = await self._setup_note()
        self._sent_note = note
        system = await self._assemble_system(turn, note)
        self._last_system = system
        tasks = await self._read_tasks() if self._read_tasks else ""
        hooks = await assemble_hook_messages(
            hooks=self._hooks,
            turn=turn,
            first_turn=not self._session_started,
            start_saved=self._start_saved,
            timeout=self._hooks_timeout_seconds,
            logger=logger,
        )
        return system, tasks, hooks

    async def _record_stop(
        self,
        unsaved: list[dict[str, Any]],
        partial: str,
        ticket: TurnTicket | None,
        status: BudgetStatus | None,
        usage: Usage,
    ) -> TurnResult:
        """Leave a stopped turn's transcript whole and saying it was stopped.

        Args:
            unsaved: The turn's opening messages, if not stored yet.
            partial: The text of the reply being written when the stop came.
            ticket: The turn's in-flight record.
            status: The budget as the turn began.
            usage: What the turn's model calls used.
        """
        if unsaved:
            await self._commit(unsaved)
        if ticket is not None:
            ticket.done()  # never resumed, not even after a restart
        await self._repair_unanswered(stopped=True)
        said = []
        if partial.strip():
            cut = Completion(text=partial)
            said = [assistant_message(cut, unsent=self._reply is not None)]
        note = {"role": "assistant", "content": STOPPED_TEXT, NOTICE_KEY: True}
        await self._commit([*said, note])
        result = TurnResult(text=STOPPED_TEXT, usage=usage, from_host=True)
        return await settle_budget(self._budget, result, status)

    def _on_usage(self, spend: SpendStop, woken_by: WokenBy) -> OnUsage:
        """Count each model call as it lands: to the turn's stop, and the budget."""

        async def on_usage(usage: Usage) -> None:
            # A call that was paid for is counted, whenever a stop comes.
            stoppable = self._stoppable
            with stoppable.guard() if stoppable else nullcontext():
                await spend.on_usage(usage)
                if self._budget is not None:
                    charged = await self._charged_to(woken_by)
                    await self._budget.record(self.thread_key, usage.cost, charged)

        return on_usage

    def _tool_started(self, inner: OnTool | None) -> OnTool:
        """Record the tool a call runs, then pass the call on."""

        async def started(call: ToolCall) -> None:
            self.current_tool = call.name
            self._on_activity()
            self._stamp(work=call.name not in TALK)
            if inner is not None:
                await inner(call)

        return started

    def _tool_ended(self, inner: OnToolResult | None) -> OnToolResult:
        """Clear the running tool once its result lands, then pass it on."""

        async def ended(call: ToolCall, result: str) -> None:
            self.current_tool = None
            self._on_activity()
            # Output only: the work began when the call did, and a call's mail to
            # its leader is saved before it returns, so it must count as heard.
            self._stamp()
            if inner is not None:
                await inner(call, result)

        return ended

    def _streamed(self, inner: OnDelta | None) -> OnDelta:
        """Stamp each piece of output as it arrives, then pass it on."""

        async def streamed(text: str) -> None:
            self._stamp()
            if inner is not None:
                await inner(text)

        return streamed

    def _stamp(self, work: bool = False) -> None:
        """Note that output arrived; with ``work``, also that work began."""
        now = time.time()
        self._seen_at = now
        if work:
            self._worked_at = now

    @property
    def stamped(self) -> bool:
        """Whether this process has stamped a turn, so ``activity`` is live."""
        return self._seen_at is not None

    async def activity(self) -> Activity:
        """Read how this thread has been going; see :class:`Activity`.

        Before this process has stamped anything, as after a restart, the
        transcript says it instead.

        Returns:
            The thread's activity.
        """
        if not self.stamped:
            return await read_activity(self._store, self.thread_key)
        return Activity(
            seen=self._seen_at,
            worked=self._worked_at,
            typed=self._typed,
            running=self._running,
            tool=self.current_tool,
        )

    def _effort_on(self, model: str) -> str | None:
        """What a turn on ``model`` asks for: its own level, else the profile's."""
        if self.effort is not None or self._defaults is None:
            return self.effort
        # A downgraded turn is not on the chat's profile.
        if model != self.model:
            return self._defaults.effort_for(model)
        return self._defaults.inherited_effort(model, self.profile)

    async def _settle_sampling(self, result: TurnResult, model: str) -> TurnResult:
        """Drop a level ``model``'s provider refused; tell the owner what changed."""
        notes = list(result.notes)
        rejected = result.rejected_effort
        if self.effort is None:
            if rejected and (note := self._refused_effort(model, rejected)):
                notes.append(note)
        elif rejected == self.effort:
            # Medium answered instead; keeping the level would cost every
            # later turn a refused call.
            self.effort = None
            if self._clear_effort is not None:
                self._clear_effort()
        if self._settings_problem is not None and (problem := self._settings_problem()):
            notes.append(problem)
        if not notes:
            return result
        notice = "\n".join(filter(None, (result.notice, *notes)))
        return replace(result, notice=notice)

    def _refused_effort(self, model: str, level: str) -> str | None:
        """Note a profile's level the model refused; say so the first time."""
        defaults = self._defaults
        if defaults is None:
            return None
        profile = self.profile if model == self.model else None
        if not defaults.refused(model, level, profile):
            return None
        own = defaults.profiles.get(profile or "")
        name = profile if own and own.effort else defaults.default
        change = (
            "/effort-global changes it"
            if name == defaults.default
            else "change it in config.yaml"
        )
        return (
            f"the profile {name} still has effort {level}, so it is tried again "
            f"after a restart; {change}"
        )

    def _own_limit(self) -> int | float | None:
        """The chat's compaction limit where it is not the default profile's."""
        own = self._limit_reader()
        if self._defaults is None:
            return own
        return self._defaults.limit_of(self.profile, own)

    def _turn_context(
        self, user_text: str, sender: str, is_group: bool | None
    ) -> TurnContext:
        """Build the context every hook of this turn is handed."""
        # The context hooks see the transcript before this user turn, in the
        # form a model is sent it (each stamp folded into its content), so a
        # hook judges relevance against the conversation as the model sees it.
        return TurnContext(
            user_text=user_text,
            messages=for_model(self._messages),
            sender=sender,
            thread_key=self.thread_key,
            channel=self._origin_channel,
            is_group=is_group,
            owner_only=self._owner_only,
        )

    async def _assemble_system(self, turn: TurnContext, note: str = "") -> str:
        """Compose the system prompt fresh each turn, never persisting it."""
        return join_system(*await self._system_parts(turn, note))

    async def _system_parts(
        self, turn: TurnContext, note: str = ""
    ) -> tuple[str, list[tuple[str, str]]]:
        """Read the system prompt: its base text, and its tagged sections."""
        base = self._base_system() + note
        if self._read_standing and (standing := await self._read_standing()):
            base = f"{base}\n\n{standing}"
        return base, await system_sections(
            soul_reader=self._read_soul,
            instructions_reader=self._read_instructions,
            session_instructions_reader=self._read_session_instructions,
            skills_reader=self._offered_skills,
            squad_instructions_reader=self._read_squad_instructions,
            turn=turn,
            timeout=self._hooks_timeout_seconds,
            logger=logger,
        )

    def _offered_skills(self) -> str:
        """List the skills, unless this chat can't load one."""
        offered = any(spec.name == LOAD_SKILL for spec in self._tools.specs())
        return self._read_skills() if offered else ""

    def _base_system(self) -> str:
        """Add what is true of this thread alone to the base prompt."""
        prompt = self._system_prompt
        # Named even before the file exists, so the agent knows where to write.
        if self._session_instructions_path:
            prompt = (
                f"{prompt}\n\nThis session's instructions file: "
                f"{self._session_instructions_path}\n"
                "It is separate from the global data/memory/Instructions.md. Empty "
                "files are not shown to you; if it is missing, create it with "
                "write_file."
            )
        return prompt

    async def _maybe_compact(
        self, on_usage: OnUsage, on_compact: Callable[[], Awaitable[None]] | None
    ) -> None:
        """Fold old history into a note once the transcript outgrows the window."""
        if self._compactor is None:
            return
        if self._compact_backoff:
            self._compact_backoff -= 1
            return
        thread = (self.thread_key, self._origin_channel or "")
        try:
            compacted = await self._compactor.compact(
                self._messages,
                system=self._last_system or self._base_system(),
                model=self.model,
                on_start=on_compact,
                overhead=self._overhead,
                thread=thread,
                tools=self._tools.specs(),
                on_usage=on_usage,
                own_limit=self._own_limit(),
            )
        except CompactionError as error:
            # The history is untouched, so the turn runs on all of it. Retrying
            # on the very next turn would cost every owner message a slow
            # notice and a few large note calls, so wait a few turns first.
            # ponytail: fixed turn count, grow it if failures persist in practice
            self._compact_backoff = BACKOFF
            logger.warning("compaction of %s failed: %s", self.thread_key, error)
            return
        if compacted is not None:
            await self._adopt(compacted)

    async def _shorten_refused(
        self,
        model: str,
        system: str,
        in_turn: int,
        on_usage: OnUsage,
        on_compact: Callable[[], Awaitable[None]] | None,
    ) -> bool:
        """Shorten a chat its model refused as too long; False if it can't be."""
        if self._compactor is None:
            return False
        logger.warning("%s is too long for %s; shortening it", self.thread_key, model)
        try:
            compacted = await self._compactor.compact(
                self._messages,
                system=system,
                model=model,
                force=True,
                on_start=on_compact,
                tools=self._tools.specs(),
                on_usage=on_usage,
                keep_last=in_turn,
            )
        except CompactionError as error:
            # The turn then fails with the model's own refusal.
            logger.warning("compaction of %s failed: %s", self.thread_key, error)
            return False
        if compacted is None:
            return False
        await self._adopt(compacted)
        return True

    async def _adopt(self, shortened: Shortened) -> None:
        """Make a shortened transcript the thread's, in the store first, then in memory.

        A failed write leaves memory as it was, so the next shortening still counts
        its tail from the same end as the database.
        """
        await self._store.shorten(self.thread_key, shortened.messages, shortened.tail)
        self._messages = shortened.messages

    def _static_overhead(self) -> int:
        """Estimate the tokens every call carries beyond the transcript."""
        # The soul, instructions, session instructions, skills and hook context
        # are learned from the first turn's reported size (reading them here
        # would consume a stateful reader).
        return static_overhead(self._system_prompt, self._tools.specs())

    async def usage(self, *, own: bool = True) -> tuple[int, Limit] | None:
        """Measure the transcript against the chat's compaction limit.

        Args:
            own: False ignores the chat's own limit and measures against the default.

        Returns:
            Tokens used now and the limit they are measured against, or None
            when compaction is not configured.
        """
        if self._compactor is None:
            return None
        own_limit = self._own_limit() if own else None
        return await self._compactor.usage(
            self._messages, self.model, self._overhead, own_limit=own_limit
        )

    async def room(self) -> Room | None:
        """Measure how near the chat is to being shortened.

        Returns:
            The measure, or None for a chat with nothing in it, or without
            compaction.
        """
        if self._compactor is None or not self._messages:
            return None
        return await self._compactor.room(
            self._messages,
            self.model,
            self._overhead,
            self._own_limit(),
            (self.thread_key, self._origin_channel or ""),
        )

    async def context_split(self) -> dict[str, int] | None:
        """Estimate what fills the chat's context, by part, for the room's bar.

        It calls no model and runs no hook: the unsaved hook blocks and the
        setup text are the ones the last turn was sent.

        Returns:
            The tokens of each part that counts toward the nearer limit, or None
            where :meth:`room` is.
        """
        room = await self.room()
        if room is None:
            return None
        if room.used != room.total:  # the message budget, which counts less
            skip = 1 if is_note(self._messages[0]) else 0
            return context_parts(self._messages[skip:])
        turn = self._turn_context("", "owner", None)
        prompt, sections = await self._system_parts(turn, self._sent_note)
        tasks = await self._read_tasks() if self._read_tasks else ""
        return context_parts(
            [*self._messages, *_unsaved_blocks(tasks, self._sent_hooks)],
            prompt=prompt,
            sections=dict(sections),
            tools=self._tools.specs(),
        )

    async def fitting(self, models: set[str]) -> set[str]:
        """Pick the models that take the chat without a shortening.

        Args:
            models: The model names to choose from.
        """
        if self._compactor is None or not self._messages:
            return models
        return await self._compactor.fitting(
            models, self._messages, self._overhead, self._own_limit()
        )

    async def context(self) -> str:
        """Describe context usage in one line, for the ``/context`` command.

        Returns:
            The transcript estimate (chars/4) plus the system/tool overhead,
            calibrated to the provider's reported prompt size, against the
            compaction threshold.
        """
        measured = await self.usage()
        if measured is None:
            return "compaction is not configured"
        used, limit = measured
        pct = round(100 * used / limit.tokens) if limit.tokens else 0
        return (
            f"~{used // 1000}k / {limit.tokens // 1000}k tokens before compaction "
            f"({pct}%), window {limit.window // 1000}k, "
            f"{len(self._messages)} messages, model {self.model}"
        )

    async def compact(self, focus: str | None = None) -> CompactResult:
        """Force a compaction now, bypassing the threshold.

        Serves ``/compact`` and idle compaction. Refuses mid-turn rather than
        block on the turn lock, so a caller never hangs behind a long reply, and
        refuses on a stopped squad's member, whose transcript waits for resume.

        Args:
            focus: What the note should concentrate on, if the caller said.

        Returns:
            How it ended, with the message to show for it.
        """
        if self._compactor is None:
            return CompactResult("failed", "compaction is not configured")
        if held := await self._stop_text():
            return CompactResult("busy", held)
        if self._lock.locked():
            return CompactResult("busy", "thread is mid-turn — try again in a moment")
        async with self._lock:
            self._compacting = True
            stoppable = self._begin_stoppable()
            try:
                return await stoppable.run(self._compact_held(self._compactor, focus))
            except Stopped:
                # Not "busy" or "failed": idle compaction would then try again.
                return CompactResult("nothing", "stopped by the owner")
            finally:
                self._compacting = False
                self._stoppable = None

    async def _compact_held(
        self, compactor: Compactor, focus: str | None
    ) -> CompactResult:
        before = len(self._messages)
        try:
            compacted = await compactor.compact(
                self._messages,
                system=self._last_system or self._base_system(),
                model=self.model,
                force=True,
                focus=focus,
                tools=self._tools.specs(),
                # Outside a turn, so no mail woke it and no turn is there to stop.
                on_usage=self._on_usage(SpendStop(None), frozenset()),
            )
        except CompactionError as error:
            logger.warning("compaction of %s failed: %s", self.thread_key, error)
            return CompactResult("failed", f"compaction failed: {error}")
        if compacted is None:
            return CompactResult("nothing", "nothing to compact")
        await self._adopt(compacted)
        return CompactResult(
            "compacted", f"compacted {before} messages into {len(compacted.messages)}"
        )

    async def _commit(self, new_messages: list[dict[str, Any]]) -> None:
        await self._store.append(self.thread_key, new_messages)
        self._messages.extend(new_messages)

    async def _repair_unanswered(self, *, stopped: bool = False) -> None:
        """Answer each call a cut-off turn left open, before the next model call."""
        repairs = []
        for call in unanswered_calls(self._messages):
            shell = stopped and call["function"]["name"] == "shell"
            result = INTERRUPTED_RESULT + (STOPPED_SHELL if shell else "")
            repairs.append(tool_message(call["id"], result))
        if repairs:
            await self._commit(repairs)

    async def record_notice(self, text: str) -> bool:
        """Record a notice from chief as an assistant message, between turns.

        Waits for a running turn, so the notice never lands between a call and
        its result. Refuses while the store holds a call or a message that no
        turn has answered, such as one a failed turn left: a notice recorded
        over it would make the resume skip that turn.

        Args:
            text: The notice's text.

        Returns:
            True once recorded; False when a call or message is still unanswered.

        Raises:
            ChatDeletedError: If the chat was deleted.
        """
        async with self._lock:
            if self._deleted:
                raise ChatDeletedError(self.thread_key)
            history = await self._store.load(self.thread_key)
            if unanswered_calls(history) or _owes_reply(history):
                return False
            await self._commit(
                [{"role": "assistant", "content": text, NOTICE_KEY: True}]
            )
            return True

    async def _live_append(self, message: dict[str, Any]) -> None:
        """Persist one turn message the instant the loop produces it.

        Memory takes the message only once the store has it, so after a failed
        write the two still agree.
        """
        self._stamp()
        self._typed = typed_by_owner((message,), self._typed)
        await self._store.append(self.thread_key, [message])
        self._messages.append(message)
