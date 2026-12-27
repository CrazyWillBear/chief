"""Host-added turn markers and delivery tags, folded in only when a model is sent.

A reply with no tool calls ends a turn, and on a channel that does not stream
(iMessage) text written beside tool calls never reaches the user; on the owner's
own iMessage threads the final text does not either (only ``text_owner`` does),
and a subagent's parent only ever reads its final text. A model
cannot tell either from the history, nor where one turn ends and the next
begins. So ``mark`` shows it, at request-build time only (never stored, so the
web history and compaction read the transcript as written):

- ``--- turn N ---`` opens each user message that starts a turn (a real inbound
  message or a wake, as ``images.loadable`` counts them). A message injected
  mid-turn (:data:`INJECTED_KEY`, which includes every hook block) joins the
  running turn and gets none, and a tool result is never a turn start. ``N``
  counts turns of the transcript sent, so it shifts after compaction.
- ``<chief:not-delivered/>`` leads the text of an assistant message that also
  calls tools, on a channel where that text is not delivered (``undelivered``),
  and of any message stored as sent nowhere (:data:`UNSENT_KEY`).
- ``<chief:sent/>`` ends the text of every other text-only assistant message: the
  final reply of a turn, which was delivered.

Everything a marker says is fixed once its message exists, so the prefix of a
transcript stays byte-stable for provider prompt caches.

A model sometimes copies a tag into its reply. ``strip_tags`` (whole text) and
``TagFilter`` (streamed text) remove any ``<chief:...>`` tag, so a copied one is
neither shown nor stored.
"""

import re
from typing import Any

from chief.provider.images import HOOK_KEY, INJECTED_KEY, SYNTHETIC_KEY, UNSENT_KEY

# Channels whose mid-turn assistant text never reaches the user (the adapter's
# ``send_delta`` is a no-op); every other channel streams it. A subagent is the
# same case, and says so with its own flag rather than a channel name.
UNSTREAMED_CHANNELS = frozenset({"imessage"})

NOT_DELIVERED = "<chief:not-delivered/>"
SENT = "<chief:sent/>"

# The one explanation of the markers, for every system prompt whose model is
# sent marked messages (the main agent's and each subagent's).
MARKERS_NOTE = (
    "Turn markers (--- turn N ---) and the <chief:sent/> and "
    "<chief:not-delivered/> tags are added by the host to show where turns "
    "begin and which of your text reached the user; never write one yourself."
)

# Said in every system prompt (the main agent's and each subagent's).
TURN_END_NOTE = (
    "A reply with no tool calls ends your turn and nothing runs after it. "
    "Never say you'll do something later unless a tool call in that same "
    "message makes it happen."
)

_TAG = re.compile(r"<chief:[a-z-]+/>")


def strip_tags(text: str) -> str:
    """Remove every ``<chief:...>`` tag from ``text``.

    Args:
        text: Text that may carry tags a model copied.

    Returns:
        ``text`` without them, trimmed only where a tag stood at an edge.
    """
    if "<chief:" not in text:
        return text
    return _TAG.sub("", text).strip()


class TagFilter:
    """``strip_tags`` for text that arrives in chunks.

    Only a tail that could still become a tag is held back. Unlike
    ``strip_tags`` it never trims, which would mean delaying whitespace.
    """

    _held = ""

    def feed(self, chunk: str) -> str:
        """Take the next chunk and return the text that is safe to show now."""
        text = _TAG.sub("", self._held + chunk)
        start = text.rfind("<")  # a tag holds no other "<", so only the last
        if start == -1 or not _could_become_tag(text[start:]):
            start = len(text)
        self._held = text[start:]
        return text[:start]

    def flush(self) -> str:
        """Return what is still held, once the stream has ended."""
        held, self._held = self._held, ""
        return held


def _could_become_tag(tail: str) -> bool:
    """Say whether more text could turn ``tail`` into a tag."""
    opener = "<chief:"
    if len(tail) <= len(opener):
        return opener.startswith(tail)
    # The two ways a tag can be unfinished: inside its name, or before ">".
    return any(_TAG.fullmatch(tail + ending) for ending in ("a/>", ">"))


def unstreamed(channel: str | None) -> bool:
    """Say whether mid-turn assistant text is lost on ``channel``.

    Args:
        channel: A thread's origin channel, or None when unknown.
    """
    return channel in UNSTREAMED_CHANNELS


def starts_turn(message: dict[str, Any]) -> bool:
    """Say whether ``message`` opens a turn (see the module docstring)."""
    if message.get("role") == "user":
        return not (message.get(INJECTED_KEY) or message.get(HOOK_KEY))
    return bool(message.get(SYNTHETIC_KEY))


def mark(
    messages: list[dict[str, Any]],
    shaped: list[dict[str, Any]],
    *,
    undelivered: bool,
) -> list[dict[str, Any]]:
    """Add turn markers and delivery tags to a transcript on its way to a model.

    Args:
        messages: The stored transcript, which says what each message is.
        shaped: ``messages`` as ``for_model`` shaped them, same length and order.
        undelivered: Whether text beside tool calls is lost on this channel.

    Returns:
        New messages where a marker was added; every other one is passed through
        as is. The stored dicts are never touched.
    """
    out = list(shaped)
    turn = 0
    for i, original in enumerate(messages):
        message = shaped[i]
        if starts_turn(original):
            turn += 1
            if original.get("role") == "user":
                out[i] = {
                    **message,
                    "content": _prefixed(
                        message.get("content"), f"--- turn {turn} ---"
                    ),
                }
        elif original.get("role") == "assistant" and isinstance(
            message.get("content"), str
        ):
            lost = bool(message.get("tool_calls")) and undelivered
            out[i] = _tagged(message, lost or bool(original.get(UNSENT_KEY)))
    return out


def _prefixed(content: Any, marker: str) -> Any:
    if isinstance(content, str):
        return f"{marker}\n{content}"
    if isinstance(content, list):  # photo parts: the marker leads as its own part
        return [{"type": "text", "text": marker}, *content]
    return content


def _tagged(message: dict[str, Any], lost: bool) -> dict[str, Any]:
    text = strip_tags(message["content"])
    if not text:
        return message
    if lost:
        return {**message, "content": f"{NOT_DELIVERED} {text}"}
    if not message.get("tool_calls"):
        return {**message, "content": f"{text}\n{SENT}"}
    return {**message, "content": text}
