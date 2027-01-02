"""The LLM provider seam.

Every model backend implements ``Provider``: a single streaming chat call that
yields ``TextDelta`` events as tokens arrive and terminates with exactly one
``Completion`` carrying the assembled assistant turn. Messages use the
OpenAI-style wire format (``role``/``content``/``tool_calls``/``tool_call_id``
dicts) — that dict shape is part of this seam's contract.
"""

import json
import logging
import re
from collections.abc import AsyncIterator, Iterable
from dataclasses import dataclass
from typing import Any, Protocol

from chief.provider.images import (
    GROUP_KEY,
    HOOK_KEY,
    IMAGES_KEY,
    STORED_ONLY_KEYS,
    loadable,
    with_images,
)
from chief.provider.markers import mark


class ProviderError(RuntimeError):
    """A model call failed (HTTP error, malformed stream, refused request)."""


logger = logging.getLogger(__name__)

CUT_OFF = "the model's reply was cut off before it finished; send your message again"


class StreamCut(ProviderError):
    """The stream ended before its finish signal, so the reply is incomplete."""


def parse_chunk(data: str, *, finished: bool) -> dict[str, Any] | None:
    """Parse one SSE data payload from a stream.

    Garbled data before the finish signal means the stream was cut. Garbled data
    after it is trailing noise (such as a usage chunk): the reply is whole, so it
    is logged and None tells the caller to stop reading.
    """
    try:
        parsed: dict[str, Any] = json.loads(data)
    except json.JSONDecodeError:
        if not finished:
            raise StreamCut(CUT_OFF) from None
        logger.warning("dropped garbled stream data after the finish signal")
        return None
    return parsed


# Backends share no error code for a request longer than the model's context
# (OpenAI/OpenRouter "maximum context length", Anthropic "prompt is too long",
# Gemini "exceeds the maximum number of tokens", xAI "maximum prompt length",
# llama.cpp "exceeds the available context size"), so the wording is all there is.
_OVERFLOW = re.compile(
    r"context[ _](length|limit|window)|prompt is too long|input is too long"
    r"|too many tokens|exceeds the maximum number of tokens"
    r"|maximum prompt length|exceeds the available context size",
    re.IGNORECASE,
)

# A rate limit counts tokens too ("too many tokens per minute"), and shortening
# a chat would not lift it. Sent mid-stream it carries no status code.
_RATE_LIMIT = re.compile(r"HTTP 429|rate[ _-]?limit|per minute", re.IGNORECASE)


def is_context_overflow(error: ProviderError) -> bool:
    """Tell whether a provider refused a request for outgrowing the model's context.

    Args:
        error: The failure a model call raised.

    Returns:
        True when the refusal reads as "too long for this model".
    """
    text = str(error)
    return _OVERFLOW.search(text) is not None and not _RATE_LIMIT.search(text)


#: Stands in for an empty assistant turn, stored or sent: providers reject an
#: assistant message with neither content nor tool calls, and one empty reply
#: would otherwise fail every later turn of its thread.
EMPTY_TURN = "(no reply)"

#: Starts a compaction summary note, a system message the model reads as history.
NOTE_PREFIX = "[compacted history summary]\n"


def is_note(message: dict[str, Any]) -> bool:
    """Report whether ``message`` is a compaction summary note."""
    return message.get("role") == "system" and str(
        message.get("content", "")
    ).startswith(NOTE_PREFIX)


@dataclass(frozen=True)
class ToolSpec:
    """Declaration of a callable tool: name, description, JSON-schema params.

    ``read_only`` marks a pure read — no filesystem, network, state, or send.
    The gate auto-approves these so they never raise an approval card (#187);
    it must stay false for anything that mutates or reaches outward.
    """

    name: str
    description: str
    parameters: dict[str, Any]
    read_only: bool = False


@dataclass(frozen=True)
class ToolCall:
    """One tool invocation requested by the model."""

    id: str
    name: str
    arguments: dict[str, Any]


@dataclass(frozen=True)
class TextDelta:
    """A streamed chunk of assistant text."""

    text: str


@dataclass(frozen=True)
class ReasoningDelta:
    """A streamed chunk of the model's reasoning (thinking) — display only."""

    text: str


@dataclass(frozen=True)
class Progress:
    """The stream is alive with nothing to show, such as a tool call being written.

    Attributes:
        usage: What the call has cost so far, where the provider says so before
            the end; a call cut off after this is counted at it.
    """

    usage: "Usage | None" = None


@dataclass(frozen=True)
class Usage:
    """Token/cost accounting for one model call."""

    prompt_tokens: int = 0
    completion_tokens: int = 0
    cost: float = 0.0

    def __add__(self, other: "Usage") -> "Usage":
        """Return the field-wise sum of two usages."""
        return Usage(
            prompt_tokens=self.prompt_tokens + other.prompt_tokens,
            completion_tokens=self.completion_tokens + other.completion_tokens,
            cost=self.cost + other.cost,
        )


@dataclass(frozen=True)
class Sampling:
    """What a call sends besides the transcript.

    Attributes:
        effort: Reasoning effort level, passed through unvalidated; None omits
            it. (To the sampling policy, None means the model's default.)
        temperature: False omits the temperature.
    """

    effort: str | None = None
    temperature: bool = True


#: The sampling of a call that asks for nothing in particular.
DEFAULT_SAMPLING = Sampling()


@dataclass(frozen=True)
class Completion:
    """Terminal stream event: the fully assembled assistant turn.

    Attributes:
        text: The assistant text.
        tool_calls: Tools the model asked to run.
        usage: What the call cost.
        reasoning: The model's thinking, display only.
        notes: One line per sampling setting a provider refused on this call
            (``chief.provider.sampling``), for the owner.
        rejected_effort: The effort level a provider refused on this call,
            when medium answered instead.
    """

    text: str
    tool_calls: tuple[ToolCall, ...] = ()
    usage: Usage = Usage()
    reasoning: str = ""
    notes: tuple[str, ...] = ()
    rejected_effort: str | None = None


ProviderEvent = TextDelta | ReasoningDelta | Progress | Completion

# Transcript keys kept for the owner's eyes only (the web UI's thinking rows):
# stored with a message, but never part of what a model is sent or measured on.
DISPLAY_ONLY_KEYS = ("reasoning",)

# A user or tool message's arrival stamp (``chief.agent.timestamps``): kept
# beside its raw ``content`` and folded in front of it only by ``for_model``, so
# every other reader of stored content sees what was actually said.
STAMP_KEY = "stamp"

# Who a user message came from (``"owner"``, ``"system"`` for a wake, ``"peer"``
# for another of the owner's sessions, ``"lead"`` for the leader of its squad,
# ``"agent"`` for a parent briefing its subagent), set by code so a reader that
# must trust only the owner (a pre_tool hook) never has to parse text for it.
# Stored only; a message without one predates the tag and is trusted by no one.
SENDER_KEY = "sender"


# The tags of the blocks code adds beside a turn's own text: a <hook> block
# (``chief.hooks.runner``) and a squad's group chat (``chief.squads.group_text``).
BLOCK_TAGS = ("hook", "group_chat")  # prefixes, so <group_chat_earlier> too
# Those and the system message's section tags: trusted structure no untrusted text
# may forge.
SECTION_TAGS = (
    "soul",
    "instructions",
    "session_instructions",
    "skills",
    "squad",  # a prefix, so <squad_tasks> too
    "proxy",
    *BLOCK_TAGS,
)


def neutralize_tags(text: str, tags: Iterable[str]) -> str:
    """Entity-escape the opening and closing forms of ``tags`` in untrusted text.

    Args:
        text: Text that may be attacker-influenced.
        tags: Tag names to escape, matched case-insensitively.

    Returns:
        ``text`` with only ``<tag`` and ``</tag`` escaped, so it cannot forge or
        close a delimiter; everything else is verbatim.
    """
    alternation = "|".join(map(re.escape, tags))
    return re.sub(
        r"<(/?(?:" + alternation + "))",
        r"&lt;\1",
        text,
        flags=re.IGNORECASE,
    )


def for_model(
    messages: list[dict[str, Any]],
    *,
    images: bool = False,
    marked: bool = False,
    undelivered: bool = False,
) -> list[dict[str, Any]]:
    """Return ``messages`` as a model may see them; the stored dicts are untouched.

    Display-only keys are dropped and each stored stamp is moved in front of its
    content. A user message not from the owner has its section and block tags
    escaped (:func:`neutralize_tags`): real blocks share its turn.

    Args:
        messages: Stored transcript.
        images: Load stored photo paths as content parts (only the real model
            call does, and only for the turn they arrived on, older ones read as
            ``[photo, shown on an earlier turn]``); otherwise ``[photo]`` stubs.
        marked: Add ``provider.markers`` turn markers and delivery tags.
        undelivered: Text beside tool calls is lost (tag it, if ``marked``).

    Returns:
        The transcript to send or measure.
    """
    # Stamps are formatted once and only prefixed here: byte-stable for caching.
    load = loadable(messages) if images else {}
    shaped = [
        _for_model(m, load.get(i, 0) if images else None)
        for i, m in enumerate(messages)
    ]
    return mark(messages, shaped, undelivered=undelivered) if marked else shaped


def _for_model(message: dict[str, Any], images: int | None) -> dict[str, Any]:
    hidden = (*DISPLAY_ONLY_KEYS, STAMP_KEY, SENDER_KEY, *STORED_ONLY_KEYS)
    untrusted = (
        message.get("role") == "user"
        # ``adapters.base.OWNER``. A block is trusted structure, whose text was
        # escaped as it was rendered.
        and message.get(SENDER_KEY) != "owner"
        and HOOK_KEY not in message
        and GROUP_KEY not in message
        and isinstance(message.get("content"), str)
    )
    if not untrusted and not any(k in message for k in hidden):
        return message
    shaped = {k: v for k, v in message.items() if k not in hidden}
    if untrusted:
        shaped["content"] = neutralize_tags(message["content"], SECTION_TAGS)
    if STAMP_KEY in message:
        shaped["content"] = f"{message[STAMP_KEY]} {shaped['content']}"
    if paths := message.get(IMAGES_KEY):
        shaped["content"] = with_images(
            str(shaped.get("content") or ""), list(paths), images
        )
    return shaped


def parse_arguments(raw: str) -> dict[str, Any]:
    """Parse streamed tool-argument JSON; surface malformed output to the tool layer.

    Args:
        raw: The assembled argument text; empty means no arguments.

    Returns:
        The arguments, or ``{"_unparsed_arguments": raw}`` when ``raw`` is not a
        JSON object.
    """
    try:
        parsed = json.loads(raw or "{}")
    except json.JSONDecodeError:
        return {"_unparsed_arguments": raw}
    if not isinstance(parsed, dict):
        return {"_unparsed_arguments": raw}
    return parsed


class Provider(Protocol):
    """Streaming chat interface every model backend implements."""

    def stream(
        self,
        *,
        model: str,
        messages: list[dict[str, Any]],
        tools: list[ToolSpec],
        sampling: Sampling = DEFAULT_SAMPLING,
    ) -> AsyncIterator[ProviderEvent]:
        """Stream one model turn; yield TextDeltas, end with one Completion.

        Args:
            model: Model id to request.
            messages: Transcript in the OpenAI dict shape.
            tools: Tools the model may call.
            sampling: The effort and temperature to send.
        """
        ...
