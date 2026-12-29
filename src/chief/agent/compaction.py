"""Context compaction: fold old history into a system note, keep the tail.

When a thread's transcript nears the model's context window, the thread's own
model writes one system note standing in for everything but the most recent
messages (:mod:`~chief.agent.compaction_note`); the note then leads the
transcript and the persisted history is truncated to match. Token counts are a
chars/4 estimate — coarse, but it only needs to keep us far from the window
edge. A compaction that fails raises :class:`CompactionError` and changes
nothing; callers decide whether that is fatal (it never is for a turn).

The threshold is ``ratio * window``, where the window tracks the thread's
*current* model (resolved per turn by :class:`~chief.agent.windows.WindowResolver`)
and ``ratio`` and the keep-rules come from the ``compaction:`` config block — all
owner-configurable. ``force=True`` (the ``/compact`` command, and idle compaction
in :mod:`~chief.agent.idle_compact`) bypasses the threshold and compacts whatever
old history exists. What stays
verbatim, and how kept tool output is trimmed, is
:mod:`~chief.agent.compaction_keep`.

A thread whose audience is more than the owner (a group chat, a friend's 1:1)
also compacts once its messages alone pass ``message_budget`` tokens — the
system prompt and the summary note are not counted. Those threads are where a
long transcript costs most and helps least; owner threads keep the window.
"""

import json
import logging
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal, Protocol

from chief.agent.compaction_keep import (
    NOTE_PREFIX,
    Split,
    is_note,
    split_tail,
    trim_messages,
)
from chief.agent.compaction_note import instruction, write_note
from chief.agent.loop import OnUsage
from chief.home import code_dir
from chief.provider.base import Provider, ToolSpec, for_model
from chief.provider.images import IMAGE_TOKENS, image_count

Budgeted = Callable[[str, str], bool]  # (thread_key, channel) -> under the budget?

logger = logging.getLogger(__name__)

DEFAULT_RATIO = 0.40
KEEP_CHAT = 10
KEEP_RECENT = 20
TRIM_TOOL_TOKENS = 1000
NOTE_MAX_TOKENS = 7500
PROMPT_FILE = code_dir() / "prompts" / "compaction.md"


@dataclass(frozen=True)
class CompactResult:
    """How a forced compaction ended."""

    status: Literal["compacted", "nothing", "busy", "failed"]
    message: str  # what ``/compact`` replies with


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


def estimate_tokens(messages: list[dict[str, Any]]) -> int:
    """Estimate tokens as serialized length over four plus a flat cost per photo.

    Args:
        messages: Transcript to measure.

    Returns:
        The rough token count, adding :data:`IMAGE_TOKENS` per stored photo.
    """
    text = sum(len(json.dumps(m)) for m in for_model(messages)) // 4
    return text + IMAGE_TOKENS * image_count(messages)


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
            ratio: Fraction of the window at which compaction triggers.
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
        self._resolver = resolver
        self._ratio = ratio
        self._keep_chat = keep_chat
        self._keep_recent = keep_recent
        self._trim_tool_tokens = trim_tool_tokens
        self._note_max_tokens = note_max_tokens
        self._prompt_file = prompt_file
        self._message_budget = message_budget
        self._budgeted = budgeted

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
    ) -> list[dict[str, Any]] | None:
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

        Returns:
            The compacted transcript, or None when nothing needs compacting.

        Raises:
            CompactionError: If no note could be written; ``messages`` is
                untouched.
        """
        split = split_tail(
            messages, keep_chat=self._keep_chat, keep_recent=self._keep_recent
        )
        if split is None:
            return None
        if not force and not await self._due(messages, split, model, thread, overhead):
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
        kept = trim_messages(split.kept, self._trim_tool_tokens)
        logger.info(
            "compacted %d messages into a note, kept %d", len(split.old), len(kept)
        )
        return [{"role": "system", "content": NOTE_PREFIX + note}, *kept]

    async def usage(
        self,
        messages: list[dict[str, Any]],
        model: str | None = None,
        overhead: int = 0,
    ) -> tuple[int, int, int]:
        """(estimated tokens, compaction threshold, window) for a transcript."""
        window = await self._resolver.resolve(model or self._model)
        return estimate_tokens(messages) + overhead, int(self._ratio * window), window

    async def _due(
        self,
        messages: list[dict[str, Any]],
        split: Split,
        model: str | None,
        thread: tuple[str, str] | None,
        overhead: int = 0,
    ) -> bool:
        if (
            self._message_budget > 0
            and thread is not None
            and self._budgeted is not None
            and self._budgeted(*thread)
            and message_tokens(messages) >= self._message_budget
            # Only when there is real history to fold: a kept tail that alone
            # passes the budget would otherwise re-summarize every turn.
            and message_tokens(split.old) >= self._message_budget // 4
        ):
            return True
        used, threshold, _ = await self.usage(messages, model, overhead)
        return used >= threshold
