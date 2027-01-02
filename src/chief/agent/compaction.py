"""Context compaction: fold old history into a system note, keep the tail.

When a thread's transcript nears the model's context window, the thread's own
model writes one system note standing in for everything but the most recent
messages (:mod:`~chief.agent.compaction_note`); the note then leads the
transcript and the persisted history is truncated to match. Token counts are a
chars/4 estimate — coarse, but it only needs to keep us far from the window
edge. A compaction that fails raises :class:`CompactionError` and changes
nothing; callers decide whether that is fatal (it never is for a turn).

The threshold is a token limit (:class:`Limit`): the chat's own ``/autocompact``
setting, else the default one, else the shipped 300k. A setting is a token count (an
int) or a share of the window (a float, 0.4 for 40%). It is capped at 95% of the
window (which tracks the thread's *current* model, resolved per turn by
:class:`~chief.agent.windows.WindowResolver`) and raised to the floor, the least
the prompt, tools and kept messages allow. A ``compaction.ratio`` other than the
shipped 0.40 decides, as ``ratio * window``, while no limit is set. ``force=True``
(the ``/compact`` command, and idle compaction in :mod:`~chief.agent.idle_compact`)
bypasses the threshold and compacts whatever old history exists. What stays
verbatim, and how kept tool output is trimmed, is
:mod:`~chief.agent.compaction_keep`.

A subagent's run is compacted between the model calls of its turn
(``keep_steps``): every request it was given stays, and at the threshold the
newest step, which the model has yet to read, is not trimmed.

A thread whose audience is more than the owner (a group chat, a friend's 1:1)
also compacts once its messages alone pass ``message_budget`` tokens — the
system prompt and the summary note are not counted. Those threads are where a
long transcript costs most and helps least; owner threads keep the window.
"""

import json
import logging
import math
from collections.abc import Awaitable, Callable, Iterable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal, NamedTuple, Protocol

from chief.agent.compaction_keep import (
    Split,
    last_step,
    split_tail,
    trim_messages,
)
from chief.agent.compaction_note import instruction, write_note
from chief.agent.model_call import OnUsage
from chief.config.schema import DEFAULT_LIMIT_TOKENS
from chief.home import code_dir
from chief.provider.base import NOTE_PREFIX, Provider, ToolSpec, for_model, is_note
from chief.provider.images import IMAGE_TOKENS, image_count, loadable

Budgeted = Callable[[str, str], bool]  # (thread_key, channel) -> under the budget?

logger = logging.getLogger(__name__)

# The config template used to write this value, so it counts as "no ratio chosen".
DEFAULT_RATIO = 0.40
# Leaves room in the window for the reply, the note and the chars/4 estimate's error.
SAFE_RATIO = 0.95
KEEP_CHAT = 10
KEEP_RECENT = 20
TRIM_TOOL_TOKENS = 1000
NOTE_MAX_TOKENS = 7500
PROMPT_FILE = code_dir() / "prompts" / "compaction.md"
# What runs uncompacted after a threshold compaction fails, before the next try:
# a chat's turns, a subagent run's model calls. The history is whole meanwhile,
# and 0.4 of the window leaves room.
BACKOFF = 5


@dataclass(frozen=True)
class CompactResult:
    """How a forced compaction ended."""

    status: Literal["compacted", "nothing", "busy", "failed"]
    message: str  # what ``/compact`` replies with


def _safe_tokens(window: int) -> int:
    """The most of a model's window a compaction limit may take."""
    return limit_tokens(SAFE_RATIO, window)  # rounded as a setting of 95% is


def _folds(split: Split | None, budget: int) -> bool:
    """Say whether there is enough old history to shorten for a message budget."""
    # Otherwise a kept tail that alone passes the budget would re-summarize
    # every turn.
    return split is not None and message_tokens(split.old) >= budget // 4


def limit_tokens(limit: int | float, window: int) -> int:
    """Turn a limit setting into tokens.

    Args:
        limit: Tokens as an int, or a share of the window as a float.
        window: The model's context window in tokens.

    Returns:
        The tokens the setting asks for, before the cap and the floor.
    """
    return round(limit * window) if isinstance(limit, float) else limit


class Room(NamedTuple):
    """How near a transcript is to being shortened, in tokens.

    ``used`` and ``limit`` measure the nearer of the chat's limits; ``total`` is
    all a call sends, whichever limit that is.
    """

    used: int
    limit: int
    total: int


@dataclass(frozen=True)
class Shortened:
    """A compacted transcript, and how many of its last messages are the kept tail."""

    messages: list[dict[str, Any]]
    # The last ``tail`` messages are the stored transcript's own tail rows.
    tail: int


@dataclass(frozen=True)
class Limit:
    """A chat's compaction limit and where it came from.

    ``tokens`` is the threshold that counts. ``asked`` is what the owner or
    the default set, in tokens, None on the ratio path; ``share`` is that setting
    when it is a share of the window. ``floor`` is the least a limit can be for
    this transcript, and ``window`` the model's context window.
    """

    tokens: int
    source: Literal["chat", "default", "ratio"]
    asked: int | None
    window: int
    floor: int
    share: float | None = None

    @property
    def safe(self) -> int:
        """The most this model may take as a limit."""
        return _safe_tokens(self.window)


async def announce(notice: Callable[[], Awaitable[None]] | None) -> None:
    """Tell the owner a compaction is about to hold up their message.

    Args:
        notice: The callback that sends it, if the sender wants one; a failure
            is only logged, since a missed notice must not stop a compaction.
    """
    if notice is None:
        return
    try:
        await notice()
    except Exception:
        logger.exception("compaction notice failed")


class WindowSource(Protocol):
    """Resolves a model name to its context window in tokens."""

    async def resolve(self, model: str) -> int:
        """Return the context window of ``model`` in tokens.

        Args:
            model: Model name to look up.
        """
        ...

    async def known(self, model: str) -> bool:
        """Tell whether :meth:`resolve` answers with ``model``'s real window.

        Args:
            model: Model name to look up.
        """
        ...


def estimate_tokens(messages: list[dict[str, Any]]) -> int:
    """Estimate tokens as serialized length over four plus a flat cost per photo.

    Args:
        messages: Transcript to measure.

    Returns:
        The rough token count, adding :data:`IMAGE_TOKENS` per stored photo.
    """
    return sum(_lengths(messages)) // 4 + IMAGE_TOKENS * image_count(messages)


def tokens_each(messages: list[dict[str, Any]]) -> list[int]:
    """Estimate each message's share of :func:`estimate_tokens`.

    Which photos load depends on the whole transcript, so a message can't be
    measured alone.

    Args:
        messages: Transcript to measure.
    """
    load = loadable(messages)
    return [
        length // 4 + IMAGE_TOKENS * load.get(i, 0)
        for i, length in enumerate(_lengths(messages))
    ]


def _lengths(messages: list[dict[str, Any]]) -> list[int]:
    return [len(json.dumps(m)) for m in for_model(messages)]


def message_tokens(messages: list[dict[str, Any]]) -> int:
    """Estimate the tokens the message budget counts.

    Args:
        messages: Transcript to measure; a leading summary note is not counted
            (the system prompt is never in it).

    Returns:
        The rough token count.
    """
    if messages and is_note(messages[0]):
        messages = messages[1:]
    return estimate_tokens(messages)


class Compactor:
    """Folds a long transcript down to a model-written note plus its recent tail."""

    def __init__(
        self,
        provider: Provider,
        model: str,
        resolver: WindowSource,
        *,
        ratio: float = DEFAULT_RATIO,
        limit: int | float = 0,
        keep_chat: int = KEEP_CHAT,
        keep_recent: int = KEEP_RECENT,
        trim_tool_tokens: int = TRIM_TOOL_TOKENS,
        note_max_tokens: int = NOTE_MAX_TOKENS,
        prompt_file: Path = PROMPT_FILE,
        message_budget: int = 0,
        budgeted: Budgeted | None = None,
    ) -> None:
        """Configure the compactor.

        Args:
            provider: Provider that streams the note.
            model: The model that writes a note when the caller names none,
                also the default for window lookups.
            resolver: Resolves a model name to its context window.
            ratio: Fraction of the window that triggers compaction when no
                limit is set; the shipped 0.40 means none was chosen.
            limit: The default limit for chats without their own, as tokens or a
                share of the window; 0 means none is set. Live:
                ``/autocompact default`` changes it.
            keep_chat: Chat messages kept verbatim past the summary note.
            keep_recent: Cap on kept messages of any kind, tool steps included.
            trim_tool_tokens: Tokens a kept tool result or call argument may
                keep before it is trimmed.
            note_max_tokens: Length cap on the note the model writes.
            prompt_file: The instruction the model gets, read fresh each time.
            message_budget: Token budget for messages alone on non-owner
                threads; 0 disables it.
            budgeted: Tells whether a ``(thread_key, channel)`` is under the
                message budget.
        """
        self._provider = provider
        self._model = model
        self.default_limit = limit
        self._budgeted = budgeted
        self.configure(
            resolver,
            ratio=ratio,
            keep_chat=keep_chat,
            keep_recent=keep_recent,
            trim_tool_tokens=trim_tool_tokens,
            note_max_tokens=note_max_tokens,
            prompt_file=prompt_file,
            message_budget=message_budget,
        )

    def configure(
        self,
        resolver: WindowSource,
        *,
        ratio: float,
        keep_chat: int,
        keep_recent: int,
        trim_tool_tokens: int,
        note_max_tokens: int,
        prompt_file: Path,
        message_budget: int,
    ) -> None:
        """Change how every chat is compacted; the default limit is set apart.

        Args:
            resolver: As in the constructor, like the rest.
            ratio: Window share that triggers compaction.
            keep_chat: Chat messages kept verbatim.
            keep_recent: Cap on kept messages.
            trim_tool_tokens: Length a kept tool result is trimmed to.
            note_max_tokens: Length cap on the note.
            prompt_file: The instruction for the note.
            message_budget: Token budget for non-owner threads; 0 is off.
        """
        self._resolver = resolver
        self._ratio = ratio
        self._keep_chat = keep_chat
        self._keep_recent = keep_recent
        self._trim_tool_tokens = trim_tool_tokens
        self._note_max_tokens = note_max_tokens
        self._prompt_file = prompt_file
        self._message_budget = message_budget

    @property
    def unset_limit(self) -> int | float:
        """The limit that applies while no default is set, as tokens or a share."""
        return DEFAULT_LIMIT_TOKENS if self._ratio == DEFAULT_RATIO else self._ratio

    async def knows_window(self, model: str) -> bool:
        """Tell whether the window of ``model`` is known, not assumed.

        Args:
            model: Model name to look up.
        """
        return await self._resolver.known(model)

    async def compact(
        self,
        messages: list[dict[str, Any]],
        *,
        system: str,
        model: str | None = None,
        force: bool = False,
        on_start: Callable[[], Awaitable[None]] | None = None,
        overhead: int = 0,
        thread: tuple[str, str] | None = None,
        focus: str | None = None,
        tools: Sequence[ToolSpec] = (),
        on_usage: OnUsage | None = None,
        own_limit: int | float | None = None,
        keep_last: int = 0,
        keep_steps: bool = False,
    ) -> Shortened | None:
        """Compact ``messages`` into a model-written note plus the kept tail.

        Args:
            messages: The thread's transcript.
            system: The system prompt the note request runs under: the
                thread's last one, so the request shares its cached prefix.
            model: The thread's current model, which writes the note and sets
                the window; defaults to the compactor's own model.
            force: Bypass the threshold and compact any old history.
            on_start: Awaited once, just before the note call, when a
                compaction is actually going to run; a failure is only logged.
            overhead: Tokens sent besides the transcript (system prompt, tool
                specs, hook context), counted toward the window threshold.
            thread: ``(thread_key, channel)``, for the message budget.
            focus: What the note should concentrate on, if the caller said.
            tools: The thread's tool specs, sent as a turn sends them: a
                transcript with tool calls needs them, and they keep the
                request's cached prefix the thread's own.
            on_usage: Sees the usage of each model call the note takes as it
                lands, those of a failed compaction too.
            own_limit: The chat's own limit, if it has one, as tokens or a share
                of the window; it beats the default and the ratio. Ignored when
                ``force`` is set.
            keep_last: The running turn's messages, all of which stay verbatim.
                With nothing older to fold, their long tool output is still
                trimmed, without a note.
            keep_steps: A subagent run's transcript: every user message stays
                verbatim, and so does the newest step, trimmed only when
                ``force`` is set. With nothing older to fold, ``force`` trims
                long tool output without a note.

        Returns:
            The compacted transcript and its kept tail's length, or None when
            nothing needs compacting.

        Raises:
            CompactionError: If no note could be written; ``messages`` is
                untouched.
        """
        split = self._split(messages, keep_last, keep_steps)
        if split is None:
            trim = keep_last or (keep_steps and force)
            return self._trimmed(messages) if trim else None
        if not force and not await self._due(
            messages, split, model, thread, overhead, own_limit, keep_steps
        ):
            return None
        prompt = instruction(self._prompt_file, split, focus, self._note_max_tokens)
        await announce(on_start)
        note = await write_note(
            self._provider,
            model or self._model,
            system,
            messages,
            prompt,
            cap=self._note_max_tokens,
            trim_tokens=self._trim_tool_tokens,
            tools=tools,
            on_usage=on_usage,
        )
        # A run's newest results are still unread unless a model refused them.
        unread = keep_steps and not force
        cut = last_step(split.kept) if unread else len(split.kept)
        kept = [
            *trim_messages(split.kept[:cut], self._trim_tool_tokens),
            *split.kept[cut:],
        ]
        logger.info(
            "compacted %d messages into a note, kept %d", len(split.old), len(kept)
        )
        return Shortened(
            messages=[{"role": "system", "content": NOTE_PREFIX + note}, *kept],
            tail=len(split.tail),
        )

    async def usage(
        self,
        messages: list[dict[str, Any]],
        model: str | None = None,
        overhead: int = 0,
        own_limit: int | float | None = None,
        keep_steps: bool = False,
    ) -> tuple[int, Limit]:
        """Estimate a transcript's tokens and the limit it is compared against.

        Args:
            messages: The thread's transcript.
            model: The model whose window caps the limit; the compactor's own
                model when None.
            overhead: Tokens sent besides the transcript.
            own_limit: The chat's own limit, if it has one.
            keep_steps: As :meth:`compact` takes it; it raises the floor.

        Returns:
            The estimated tokens (transcript plus overhead) and the limit.
        """
        floor = self._floor(messages, overhead, keep_steps)
        used = estimate_tokens(messages) + overhead
        return used, await self._limit(model, floor, own_limit)

    async def _limit(
        self, model: str | None, floor: int, own_limit: int | float | None
    ) -> Limit:
        """The limit on ``model``, for a transcript that can't go under ``floor``."""
        window = await self._resolver.resolve(model or self._model)
        if (
            own_limit is None
            and not self.default_limit
            and self._ratio != DEFAULT_RATIO
        ):
            tokens = min(int(self._ratio * window), _safe_tokens(window))
            return Limit(tokens, "ratio", None, window, floor)
        source: Literal["chat", "default"] = "chat" if own_limit else "default"
        setting = own_limit or self.default_limit or DEFAULT_LIMIT_TOKENS
        asked = limit_tokens(setting, window)
        tokens = min(max(asked, floor), _safe_tokens(window))
        share = setting if isinstance(setting, float) else None
        return Limit(tokens, source, asked, window, floor, share)

    def _trimmed(self, messages: list[dict[str, Any]]) -> Shortened | None:
        """Trim the tool output of a transcript kept whole; None if none is long."""
        trimmed = trim_messages(messages, self._trim_tool_tokens)
        if estimate_tokens(trimmed) >= estimate_tokens(messages):
            return None
        return Shortened(messages=trimmed, tail=len(trimmed))

    def _split(
        self,
        messages: list[dict[str, Any]],
        keep_last: int = 0,
        keep_steps: bool = False,
    ) -> Split | None:
        return split_tail(
            messages,
            keep_chat=self._keep_chat,
            keep_recent=self._keep_recent,
            keep_last=keep_last,
            keep_steps=keep_steps,
        )

    def _floor(
        self,
        messages: list[dict[str, Any]],
        overhead: int,
        keep_steps: bool = False,
    ) -> int:
        """The least limit that keeps a compacted transcript under itself.

        Counts what a compaction leaves behind: the tokens sent besides the
        transcript, the note at its cap, and the kept tail. A leading note is
        replaced by the new one, so it is not counted.
        """
        split = self._split(messages, keep_steps=keep_steps)
        kept = split.kept if split else messages
        if kept and is_note(kept[0]):
            kept = kept[1:]
        tokens = (
            overhead
            + self._note_max_tokens
            + estimate_tokens(trim_messages(kept, self._trim_tool_tokens))
        )
        return math.ceil(tokens / 1000) * 1000

    async def room(
        self,
        messages: list[dict[str, Any]],
        model: str | None,
        overhead: int,
        own_limit: int | float | None,
        thread: tuple[str, str],
    ) -> Room:
        """Measure a transcript against whichever of its limits is nearer.

        Args:
            messages: The thread's transcript.
            model: The thread's model, as :meth:`usage` takes it.
            overhead: Tokens sent besides the transcript.
            own_limit: The chat's own limit, if it has one.
            thread: ``(thread_key, channel)``, for the message budget.
        """
        total, limit = await self.usage(messages, model, overhead, own_limit)
        budget = self._budget_of(thread)
        if budget:
            counted = message_tokens(messages)
            # Over a budget that won't shorten it, it would read full for good.
            stuck = counted >= budget and not _folds(self._split(messages), budget)
            if counted * limit.tokens > total * budget and not stuck:
                return Room(counted, budget, total)
        return Room(total, limit.tokens, total)

    async def fitting(
        self,
        models: Iterable[str],
        messages: list[dict[str, Any]],
        overhead: int,
        own_limit: int | float | None,
    ) -> set[str]:
        """Pick the models that take a transcript without shortening it.

        Args:
            models: The model names to choose from.
            messages: The thread's transcript.
            overhead: Tokens sent besides the transcript.
            own_limit: The chat's own limit, if it has one.
        """
        # As :meth:`usage` compares them, but measured once for all the models.
        floor = self._floor(messages, overhead)
        used = estimate_tokens(messages) + overhead
        return {
            model
            for model in models
            if used < (await self._limit(model, floor, own_limit)).tokens
        }

    def _budget_of(self, thread: tuple[str, str] | None) -> int:
        """The thread's message budget; 0 for none."""
        if thread is None or self._budgeted is None or self._message_budget <= 0:
            return 0
        return self._message_budget if self._budgeted(*thread) else 0

    async def _due(
        self,
        messages: list[dict[str, Any]],
        split: Split,
        model: str | None,
        thread: tuple[str, str] | None,
        overhead: int = 0,
        own_limit: int | float | None = None,
        keep_steps: bool = False,
    ) -> bool:
        if (
            (budget := self._budget_of(thread))
            and message_tokens(messages) >= budget
            and _folds(split, budget)
        ):
            return True
        used, limit = await self.usage(messages, model, overhead, own_limit, keep_steps)
        return used >= limit.tokens
