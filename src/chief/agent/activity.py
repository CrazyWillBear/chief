"""How a thread has been going: when output came, work ran, and a turn was typed.

A live session keeps these stamps itself. Without one, as after a restart, the
transcript is the record, so a quiet member is judged the same way either way.
"""

from collections.abc import Iterable
from dataclasses import dataclass
from typing import Any

from chief.adapters.base import OWNER
from chief.agent.reply_reminder import TALK
from chief.persistence.store import MessageStore
from chief.provider.base import SENDER_KEY
from chief.provider.images import GROUP_KEY, HOOK_KEY, MAIL_ID_KEY


@dataclass(frozen=True)
class Activity:
    """What a thread's activity says, in epoch seconds.

    Attributes:
        seen: When output last arrived; None when the thread has none.
        worked: When its last turn began or its last non-talk tool call ran;
            None when it has no turn.
        typed: Whether the owner gave the latest turn its work (see
            :func:`typed_by_owner`).
        running: Whether a turn is in progress in this process.
        tool: The tool the running turn is in, if any.
    """

    seen: float | None = None
    worked: float | None = None
    typed: bool = False
    running: bool = False
    tool: str | None = None


async def read_activity(store: MessageStore, thread_key: str) -> Activity:
    """Read a thread's activity from its transcript; nothing is running.

    Args:
        store: The transcript store.
        thread_key: The thread's key.

    Returns:
        The thread's activity, with ``running`` and ``tool`` unset.
    """
    rows = await store.timed_messages(thread_key)
    if not rows:
        return Activity()
    seen = rows[-1][0]
    # A turn ends with its closing message, which is the last row of a finished
    # turn; the turn in progress, if any, starts after the closing before it.
    last = len(rows) - 1
    ended = is_closing(rows[last][1])
    start = next(
        (
            index + 1
            for index in range(last - 1 if ended else last, -1, -1)
            if is_closing(rows[index][1])
        ),
        0,
    )
    # Its opener is the first message that is not a hook's output.
    opening = next(
        (index for index in range(start, len(rows)) if HOOK_KEY not in rows[index][1]),
        None,
    )
    if opening is None:
        return Activity(seen=seen)
    worked = rows[opening][0]
    for at, message in rows[opening + 1 :]:
        if message.get("role") == "assistant" and any(
            call["function"]["name"] not in TALK
            for call in message.get("tool_calls") or []
        ):
            worked = at
    typed = typed_by_owner(m for _, m in rows[start:])
    return Activity(seen=seen, worked=worked, typed=typed)


def typed_by_owner(span: Iterable[dict[str, Any]]) -> bool:
    """Tell whether the owner gave a turn its work, from the turn's messages.

    The turn's span is its opener, the messages that join it, and its closing
    message, in order. Who last gave it work decides: the owner's own text
    makes it the owner's, and mail (opening or joining, from anyone, the owner
    included) makes it not. Notes, unread group posts, approval outcomes,
    subagent results and resumes give no work, so they change nothing.

    Args:
        span: The turn's messages, oldest first.

    Returns:
        True when the owner's text was the last to give the work.
    """
    typed = False
    for message in span:
        if message.get(HOOK_KEY) or message.get(GROUP_KEY):
            continue
        if MAIL_ID_KEY in message:
            typed = False
        elif message.get(SENDER_KEY) == OWNER:
            typed = True
    return typed


def is_closing(message: dict[str, Any]) -> bool:
    """Tell whether a message is an answer that ends a turn: text, no tool call."""
    return message.get("role") == "assistant" and not message.get("tool_calls")
