"""Native tool ``reply``: answers in the chat it is called from, and in no other.

Only chats with other people are offered it. It takes no recipient, so the text can
only go back to the chat the turn came from. The owner's own handle is refused.
"""

import json
from collections.abc import Awaitable, Callable
from typing import Any

from chief.agent.text_owner import IMESSAGE_CHANNEL
from chief.policy import GROUP_THREAD, Audience
from chief.provider.base import ToolSpec
from chief.recipients import REPLY
from chief.tools import Tool, ToolContext, ToolRegistry

REPLIED = "ok: sent to this chat"

# Sends ``(thread, text)`` over the core iMessage adapter, for a one-to-one chat.
Send = Callable[[str, str], Awaitable[None]]
# Runs ``imsg`` with the given arguments and returns its stdout.
Imsg = Callable[..., Awaitable[str]]

_SPEC = ToolSpec(
    name=REPLY,
    description=(
        "Send text to the people in this chat, and to no other chat: there is no "
        "recipient to name, so the text goes back where this turn came from. Use it "
        "in place of imsg send in monitors and notes."
    ),
    parameters={
        "type": "object",
        "properties": {"text": {"type": "string", "description": "plain text"}},
        "required": ["text"],
    },
)


async def _group_chat_id(thread: str, imsg: Imsg) -> str | None:
    """Return the id imsg knows the group by, if exactly one chat has ``thread``."""
    chats: list[dict[str, Any]] = json.loads(await imsg("chats", "--json") or "[]")
    ids = [str(chat["id"]) for chat in chats if chat.get("chat_identifier") == thread]
    return ids[0] if len(ids) == 1 else None


def register_reply_tool(
    registry: ToolRegistry, audience: Audience, send: Send, imsg: Imsg
) -> None:
    """Register ``reply``.

    Args:
        registry: Registry to add the tool to.
        audience: Tells whether a thread's surface is the owner's.
        send: Sends a text to a one-to-one chat; raises when it fails.
        imsg: Runs ``imsg``; a group is answered through it.
    """

    async def reply(text: str, context: ToolContext | None = None) -> str:
        if context is None or context.subagent is not None:
            return "error: reply is for a session's own turn"
        thread = context.thread_key
        if context.channel != IMESSAGE_CHANNEL or audience(context.channel, thread):
            return "error: reply only works in an iMessage chat with other people"
        if not text.strip():
            return "error: reply needs some text"
        try:
            if GROUP_THREAD.match(thread):
                chat_id = await _group_chat_id(thread, imsg)
                if chat_id is None:
                    return f"error: {thread} is not exactly one group chat"
                await imsg("send", "--chat-id", chat_id, "--text", text)
            else:
                await send(thread, text)
        except (OSError, RuntimeError, ValueError, KeyError, TypeError) as error:
            return f"error: reply did not send: {error}"
        return REPLIED

    registry.register(Tool(_SPEC, reply, wants_context=True))
