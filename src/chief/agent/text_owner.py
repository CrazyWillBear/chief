"""Native tool: text the owner from their own iMessage thread.

On such a thread it is the only way the agent's words reach the phone: a turn that
would end with no text is reminded (:mod:`chief.agent.reply_reminder`), and the
dispatcher sends none of the turn's own words.
"""

import time
from collections.abc import Awaitable, Callable

from chief.agent.reply_reminder import Reply, reminder
from chief.policy import Audience
from chief.provider.base import ToolSpec
from chief.tools import SentText, Tool, ToolContext, ToolRegistry

IMESSAGE_CHANNEL = "imessage"
TEXT_OWNER = "text_owner"
# The loop tells a text that went out from a failed one by how the result starts.
TEXTED = "ok: sent to the owner"

# Said in the system prompt of every thread the tool works in.
TEXT_OWNER_RULE = (
    "The owner sees only what you send with text_owner. Nothing else you write "
    "reaches them, your final reply included."
)

REMINDER = reminder(
    "The owner got no text about your latest input, because no text_owner call "
    "has gone through since it arrived. If that was intended, end your turn again."
)
TEXT_REPLY = Reply(tool=TEXT_OWNER, sent=TEXTED, reminder=REMINDER)

_SPEC = ToolSpec(
    name=TEXT_OWNER,
    description=(
        "Text the owner's phone, at once. Works only in the owner's own "
        "iMessage thread, where it is the only way your words reach them. Call "
        "it as often as the turn needs: say you're on it, work, then text the "
        "result. Send nothing when nothing is worth the owner's attention."
    ),
    parameters={
        "type": "object",
        "properties": {"text": {"type": "string", "description": "plain text"}},
        "required": ["text"],
    },
)


class Unconfirmed(Exception):
    """Messages took a text but never said that it went out."""

    def __init__(self) -> None:
        """Say what its sender should know."""
        super().__init__(
            "it was not confirmed in time, so it may not have gone out. "
            "Do not send it again unasked: it could arrive twice."
        )


def only_text_owner(channel: str | None, thread: str, audience: Audience) -> bool:
    """Say whether ``text_owner`` is the only way to reach a thread's surface.

    Args:
        channel: The thread's channel, or None when unknown.
        thread: The thread key.
        audience: Tells whether a thread's surface is the owner's.

    Returns:
        True for the owner's own iMessage threads.
    """
    return channel == IMESSAGE_CHANNEL and audience(channel, thread)


def register_text_owner_tool(
    registry: ToolRegistry,
    audience: Audience,
    send: Callable[[str, str], Awaitable[None]],
) -> None:
    """Register ``text_owner``.

    Args:
        registry: Registry to add the tool to.
        audience: Tells whether a thread's surface is the owner's.
        send: Sends ``(thread, text)`` over iMessage; raises when it fails.
    """

    async def text_owner(text: str, context: ToolContext | None = None) -> str:
        if context is None or context.subagent is not None:
            return "error: text_owner is for a session's own turn"
        if not only_text_owner(context.channel, context.thread_key, audience):
            return "error: text_owner only works in the owner's own iMessage thread"
        if not text.strip():
            return "error: text_owner needs some text"
        # Here, not at the call: that one can wait on a card, and the owner read on.
        at = time.time()
        try:
            await send(context.thread_key, text)
        except Unconfirmed as doubt:
            # No error: the loop would say that nothing went out.
            return f"{TEXTED}, but {doubt}"
        return SentText(TEXTED, at)

    registry.register(Tool(_SPEC, text_owner, wants_context=True))
