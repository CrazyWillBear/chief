"""Pure view helpers: turn stored wire messages into display rows."""

import json
from typing import Any

from chief.agent.text_owner import TEXT_OWNER, TEXTED
from chief.peers.envelope import mail_view
from chief.provider.base import EMPTY_TURN, NOTE_PREFIX, is_note
from chief.provider.images import (
    GROUP_KEY,
    HOOK_KEY,
    MAIL_ID_KEY,
    SENT_AT_KEY,
    SYNTHETIC_KEY,
    UNSENT_KEY,
)

# The line a shortening leaves: the folded rows lie above it, the short version below.
SHORTENED_LINE = "chief works from a short version of everything above this line"


def _content_text(content: Any) -> str:
    """Return the text of a wire message's content, ignoring non-text blocks."""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "".join(
            block.get("text", "")
            for block in content
            if isinstance(block, dict) and block.get("type") == "text"
        )
    return ""


def render_transcript(
    messages: list[dict[str, Any]], older: int | None = None
) -> list[dict[str, Any]]:
    """Map stored wire messages to display rows the UI renders, in order.

    A user/assistant message with text becomes an ``{role: owner|chief, text}``
    row, with ``unsent: True`` when it was sent nowhere, and ``group: new|earlier``
    when it came from the squad's group chat, not typed here. Each tool call becomes
    its own ``{role: tool, call_id, name}`` row with no args or result (see
    :func:`find_tool_call`), so the payload tracks message count, not
    tool-output size. A ``text_owner`` call that reached the owner is the
    chief row of its text, with its ``call_id``, instead (what the cockpit shows
    live too). System prompts, bare tool-result messages and
    saved hook context (marked ``HOOK_KEY``, host-written, not the owner's)
    drop out.

    A compaction note becomes a ``{role: shortened, text, summary}`` line: the
    folded rows lie above it, and ``summary`` is the note's text, which the line
    opens to show. The first message carries ``older``, the id of the first row
    when folded rows sit above the messages, and then it gets an ``id`` too. A
    note with nothing above it (a legacy one) gives no line.

    Args:
        messages: Stored wire messages, oldest first.
        older: The id of ``messages[0]`` when folded rows sit above it, else None.

    Returns:
        The display rows.
    """
    rows: list[dict[str, Any]] = []
    results = {
        m.get("tool_call_id"): m.get("content")
        for m in messages
        if m.get("role") == "tool"
    }
    for index, message in enumerate(messages):
        if is_note(message):
            if index == 0 and older is None:
                continue
            summary = str(message.get("content") or "").removeprefix(NOTE_PREFIX)
            line: dict[str, Any] = {
                "role": "shortened",
                "text": SHORTENED_LINE,
                "summary": summary,
            }
            if index == 0:
                line["id"] = older
            rows.append(line)
            continue
        role = message.get("role")
        if role not in ("user", "assistant") or message.get(HOOK_KEY):
            continue
        # Stored reasoning (display only) leads the step it produced.
        thinking = str(message.get("reasoning") or "").strip()
        if thinking:
            rows.append({"role": "thinking", "text": thinking})
        text = _content_text(message.get("content")).strip()
        mail = mail_view(text) if MAIL_ID_KEY in message else None
        if mail:
            text = mail.body
        if text:
            row: dict[str, Any] = {
                "role": "owner" if role == "user" else "chief",
                "text": text,
            }
            if mail:
                row["mail"] = mail.sender
                if mail.notice:
                    row["notice"] = True
            if message.get(UNSENT_KEY):
                row["unsent"] = True
            if kind := message.get(GROUP_KEY):
                row["group"] = kind
            rows.append(row)
        for call in message.get("tool_calls") or []:
            function = call.get("function", {})
            call_id = call.get("id", "")
            if function.get("name") == TEXT_OWNER and results.get(call_id) == TEXTED:
                text = _parse_args(function.get("arguments")).get("text", "")
                rows.append({"role": "chief", "text": str(text), "call_id": call_id})
                continue
            rows.append(
                {
                    "role": "tool",
                    "call_id": call_id,
                    # A chief-written call shows its own label (the approval's
                    # verdict), not the tool name the model sees.
                    "name": message.get(SYNTHETIC_KEY) or function.get("name", ""),
                }
            )
    return rows


def has_news(messages: list[dict[str, Any]]) -> bool:
    """Tell whether unseen messages hold a chief text the owner was sent.

    That is a chief reply, a notice chief wrote, or a text_owner call that reached the
    phone. Owner text, mail from other sessions, tool calls, a failed text, text that
    went nowhere (``unsent``), the placeholder for a turn that answered nothing and
    squad group context do not count. The result of a sent text counts without its
    call, which may be older than the mark.

    Args:
        messages: A chat's unseen wire messages, oldest first.

    Returns:
        True when one of them is a chief text the owner was sent.
    """
    if any(SENT_AT_KEY in message for message in messages):
        return True
    # ponytail: renders the whole unseen tail on every /sessions; fine while unread
    # tails stay short, cache per thread if they grow.
    return any(
        row["role"] == "chief" and not row.get("unsent") and row["text"] != EMPTY_TURN
        for row in render_transcript(messages)
    )


def find_tool_call(
    messages: list[dict[str, Any]], call_id: str
) -> tuple[str, dict[str, Any], str | None] | None:
    """Find one tool call's name, parsed args, and result in a transcript.

    Args:
        messages: Stored wire messages, oldest first.
        call_id: The tool call's id.

    Returns:
        ``(name, args, result)``, where ``result`` is None while the call has
        no result yet (the turn is still running, or a crash left it unrepaired).
        None outright when the call id is absent: the turn has not reached it,
        or compaction folded it away. A reused id gives the last call with it,
        and the first result after that call.
    """
    found: tuple[str, dict[str, Any], str | None] | None = None
    for message in messages:
        role = message.get("role")
        if role == "assistant":
            for call in message.get("tool_calls") or []:
                if call.get("id") == call_id:
                    function = call.get("function", {})
                    args = _parse_args(function.get("arguments"))
                    found = (function.get("name", ""), args, None)
        elif role == "tool" and message.get("tool_call_id") == call_id:
            if found is not None and found[2] is None:
                found = (found[0], found[1], str(message.get("content", "")))
    return found


def tool_call_response(
    messages: list[dict[str, Any]], call_id: str, busy: bool
) -> dict[str, Any]:
    """Build the lazy tool-call endpoint's JSON body.

    Args:
        messages: Stored wire messages, oldest first.
        call_id: The tool call's id.
        busy: Whether the thread's live session is mid-turn; the only signal
            left once the call id is not in the transcript at all.

    Returns:
        ``ok`` with name, args and result, or a ``pending`` / ``compacted``
        status (see :func:`find_tool_call`).
    """
    found = find_tool_call(messages, call_id)
    if found is None:
        return {"status": "pending" if busy else "compacted"}
    name, args, result = found
    if result is None:
        return {"status": "pending"}
    return {"status": "ok", "name": name, "args": args, "result": result}


def _parse_args(raw: Any) -> dict[str, Any]:
    if not isinstance(raw, str):
        return {}
    try:
        parsed = json.loads(raw)
    except json.JSONDecodeError:
        return {}
    return parsed if isinstance(parsed, dict) else {}
