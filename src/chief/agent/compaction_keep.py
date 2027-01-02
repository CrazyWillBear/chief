"""What a compaction keeps word for word, and how kept tool output is trimmed.

The kept tail is the last ``keep_chat`` chat messages (a user message, or an
assistant message that calls no tools), capped at ``keep_recent`` messages of
any kind — tool steps count toward the cap but not toward ``keep_chat``, so a
long tool run cannot keep the whole run. A tail never opens on a tool result
(its call is gone), and when it opens inside a turn the user message that
started that turn is pinned in front of it: the latest request survives
verbatim even after a long tool run. A compaction in the middle of a turn asks
for more: ``keep_last`` messages, and back to the request before them, are all
kept whatever the caps say, so no tool call of the turn is folded and run again.
A subagent's run is one long turn, so it asks for ``keep_steps`` instead: every
user message (its task and its parent's) is pinned, and the newest step is kept.

Trimming is for what is kept: a tool result or tool-call argument over the
budget keeps its first and last half around a marker. Everything else, user
messages included, is kept exactly.
"""

import json
from dataclasses import dataclass
from typing import Any

from chief.provider.base import is_note, parse_arguments

CHARS_PER_TOKEN = 4  # the coarse estimate every compaction budget uses
TRIM_MARK = "\n[trimmed for compaction]\n"


@dataclass(frozen=True)
class Split:
    """A transcript divided into what a compaction folds and what it keeps."""

    old: list[dict[str, Any]]  # everything before the tail, bar the pinned
    # Requests before the tail that stay: the one the tail is the middle of, or
    # with ``keep_steps`` every one.
    pinned: list[dict[str, Any]]
    tail: list[dict[str, Any]]

    @property
    def kept(self) -> list[dict[str, Any]]:
        """The messages that stay verbatim: the pinned, then the tail."""
        return [*self.pinned, *self.tail]


def split_tail(
    messages: list[dict[str, Any]],
    *,
    keep_chat: int,
    keep_recent: int,
    keep_last: int = 0,
    keep_steps: bool = False,
) -> Split | None:
    """Divide ``messages`` into the part to fold and the tail to keep.

    Args:
        messages: The thread's transcript; a leading note is folded into the
            next one, never kept.
        keep_chat: Chat messages to keep.
        keep_recent: Hard cap on kept messages of any kind.
        keep_last: Messages at the end that are kept despite both caps, along
            with whatever is between them and the user message before them.
        keep_steps: Keep every user message, and the last assistant message
            with what follows it despite both caps.

    Returns:
        The split, or None when nothing but the note would be folded.
    """
    floor = 1 if messages and is_note(messages[0]) else 0
    end = len(messages)
    start, chat = end, 0
    while start > floor and chat < keep_chat and end - start < keep_recent:
        start -= 1
        chat += _is_chat(messages[start])
    while start < end and messages[start]["role"] == "tool":
        start += 1  # its call was cut off; a lone result means nothing
    if keep_last:
        must = max(floor, end - keep_last)
        while must > floor and messages[must]["role"] != "user":
            must -= 1
        start = min(start, must)
    if keep_steps:
        start = min(start, last_step(messages))
    pins = _pins(messages, floor, start, every=keep_steps)
    old = [m for i, m in enumerate(messages[:start]) if i not in pins]
    if len(old) <= floor:
        return None
    return Split(old, [messages[i] for i in pins], messages[start:])


def last_step(messages: list[dict[str, Any]]) -> int:
    """Find where the newest step starts.

    Args:
        messages: A transcript.

    Returns:
        The index of the last assistant message, or the length if there is none.
    """
    return next(
        (
            i
            for i in range(len(messages) - 1, -1, -1)
            if messages[i]["role"] == "assistant"
        ),
        len(messages),
    )


def _pins(
    messages: list[dict[str, Any]], floor: int, start: int, *, every: bool
) -> list[int]:
    """Pick the user messages before ``start`` that stay, oldest first."""
    asks = [i for i in range(floor, start) if messages[i]["role"] == "user"]
    if every:
        return asks
    inside = start < len(messages) and messages[start]["role"] != "user"
    return asks[-1:] if inside else []


def trim_messages(messages: list[dict[str, Any]], budget: int) -> list[dict[str, Any]]:
    """Copy ``messages`` with oversized tool results and call arguments cut.

    Args:
        messages: The kept tail; never modified.
        budget: Tokens a tool result or a call's string argument may keep.

    Returns:
        The messages, copied where something was trimmed.
    """
    return [_trim_message(m, budget) for m in messages]


def trim_text(text: str, budget: int) -> str:
    """Keep the first and last half of the budget around a marker.

    Args:
        text: The text to trim.
        budget: Tokens to keep, estimated as characters over four.

    Returns:
        ``text`` itself unless trimming makes it shorter.
    """
    limit = budget * CHARS_PER_TOKEN
    if len(text) <= limit + len(TRIM_MARK):
        return text
    half = limit // 2
    return text[:half] + TRIM_MARK + text[len(text) - half :]


def _is_chat(message: dict[str, Any]) -> bool:
    role = message["role"]
    return role == "user" or (role == "assistant" and not message.get("tool_calls"))


def _trim_message(message: dict[str, Any], budget: int) -> dict[str, Any]:
    if message["role"] == "tool" and isinstance(message.get("content"), str):
        return {**message, "content": trim_text(message["content"], budget)}
    if message["role"] == "assistant" and message.get("tool_calls"):
        calls = [_trim_call(call, budget) for call in message["tool_calls"]]
        return {**message, "tool_calls": calls}
    return message


def _trim_call(call: dict[str, Any], budget: int) -> dict[str, Any]:
    function = call.get("function")
    if not isinstance(function, dict) or not isinstance(function.get("arguments"), str):
        return call
    arguments = _trim_arguments(function["arguments"], budget)
    return {**call, "function": {**function, "arguments": arguments}}


def _trim_arguments(raw: str, budget: int) -> str:
    """Shrink long string values, keeping the arguments valid JSON."""
    if len(raw) <= budget * CHARS_PER_TOKEN:
        return raw
    parsed = parse_arguments(raw)
    if parsed == {"_unparsed_arguments": raw}:
        return trim_text(raw, budget)  # not JSON to begin with: cut it as text
    return json.dumps(_trim_strings(parsed, budget))


def _trim_strings(value: Any, budget: int) -> Any:
    if isinstance(value, str):
        return trim_text(value, budget)
    if isinstance(value, list):
        return [_trim_strings(v, budget) for v in value]
    if isinstance(value, dict):
        return {k: _trim_strings(v, budget) for k, v in value.items()}
    return value
