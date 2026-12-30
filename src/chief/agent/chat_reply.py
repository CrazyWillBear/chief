"""Native tool ``reply``: answers in the chat it is called from, and in no other.

Only chats with other people are offered it. It takes no recipient, so the text can
only go back to the chat the turn came from. The owner's own handle is refused.
"""

from collections.abc import Awaitable, Callable

from chief.agent.text_owner import IMESSAGE_CHANNEL, Unconfirmed
from chief.handover import DESKTOP_CLOSED, desktop_closed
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
            if desktop_closed():
                raise RuntimeError(DESKTOP_CLOSED)
            if GROUP_THREAD.match(thread):
                await imsg("send", "--chat-identifier", thread, "--text", text)
            else:
                await send(thread, text)
        except Unconfirmed as doubt:
            # No error: the loop would say that nothing went out.
            return f"{REPLIED}, but {doubt}"
        except (OSError, RuntimeError, ValueError, KeyError) as error:
            return f"error: reply did not send: {error}"
        return REPLIED

    registry.register(Tool(_SPEC, reply, wants_context=True))
