"""How a thread has been going: when output came, work ran, and a turn was typed.

A live session keeps these stamps itself. Without one, as after a restart, the
transcript is the record, so a quiet member is judged the same way either way.
"""

from collections.abc import Iterable
from dataclasses import dataclass
from typing import Any

from chief.agent.reply_reminder import TALK
from chief.persistence.store import MessageStore
from chief.provider.base import SENDER_KEY
from chief.provider.images import (
    GROUP_EARLIER,
    GROUP_KEY,
    GROUP_NEW,
    HOOK_KEY,
    MAIL_ID_KEY,
    NOTE_KEY,
    NOTICE_KEY,
)


@dataclass(frozen=True)
class Activity:
    """What a thread's activity says, in epoch seconds.

    Attributes:
        seen: When output last arrived; None when the thread has none.
        worked: When its last turn began or its last non-talk tool call ran;
            None when it has no turn.
        typed: Whether the owner's text was the last to give the thread work
            (see :func:`typed_by_owner`).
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
    # A notice is chief's own word, not a turn: it must not look like one.
    rows = [
        row
        for row in await store.timed_messages(thread_key)
        if NOTICE_KEY not in row[1]
    ]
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
    return Activity(seen=seen, worked=worked, typed=typed_by_owner(m for _, m in rows))


def typed_by_owner(messages: Iterable[dict[str, Any]], typed: bool = False) -> bool:
    """Fold messages into who last gave the thread its work.

    Args:
        messages: Messages, oldest first.
        typed: The answer before them.

    Returns:
        True when the owner's text was the last to give the work.
    """
    for message in messages:
        given = gives_work(message)
        if given is not None:
            typed = given
    return typed


def gives_work(message: dict[str, Any]) -> bool | None:
    """Tell who a message gives the work of its turn to, if it gives any.

    The owner's own text gives it to the owner (True), and so does the owner's
    group post that woke its reader: the owner asked, the reader only answers.
    Other mail gives it away (False), a member's group post that woke its reader
    included. Nothing else gives work: a note, the group context before a post,
    hook output, an approval outcome, a subagent's result or a resume (None).

    Args:
        message: One stored or built message.

    Returns:
        True for the owner, False for mail, None for nothing.
    """
    if (
        message.get(HOOK_KEY)
        or message.get(NOTE_KEY)
        or message.get(GROUP_KEY) == GROUP_EARLIER
    ):
        return None
    # adapters.base.OWNER is not imported here (cycle).
    from_owner = message.get(SENDER_KEY) == "owner"
    if from_owner and message.get(GROUP_KEY) == GROUP_NEW:
        return True
    if MAIL_ID_KEY in message:
        return False
    if from_owner:
        return True
    return None


def is_closing(message: dict[str, Any]) -> bool:
    """Tell whether a message is an answer that ends a turn: text, no tool call."""
    return message.get("role") == "assistant" and not message.get("tool_calls")
