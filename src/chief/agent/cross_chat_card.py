"""The owner's card for a schedule or monitor an agent aims at another chat.

It is asked for when people other than the owner are in either chat: the one whose
agent makes the call, or the one the schedule or monitor would wake.
"""

from chief.agent.manager import SessionManager
from chief.gate import WipeCard
from chief.provider.base import ToolCall
from chief.tools import ToolContext

CROSS_CHAT_RULE = "cross_chat_timer"
TARGET_REASON = "other people are in the chat this would wake"
ASKER_REASON = "other people are in the chat that asks to wake another one"
_TIMER_TOOLS = ("schedule", "monitor")
_AIMING_ACTIONS = ("create", "retarget")


async def cross_chat_card(
    manager: SessionManager, call: ToolCall, context: ToolContext
) -> WipeCard | None:
    """Name the card a call needs for the chat it aims a schedule or monitor at.

    Args:
        manager: Knows each chat's channel, and so who is in it.
        call: The tool call.
        context: The chat that makes the call.

    Returns:
        The card, or None for a call that aims at its own chat, between two chats of
        the owner's alone, or at a session the tool itself refuses.
    """
    if call.name not in _TIMER_TOOLS:
        return None
    if call.arguments.get("action") not in _AIMING_ACTIONS:
        return None
    caller = context.thread_key
    target = str(call.arguments.get("target_session") or caller)
    if target == caller:
        return None
    channel = await manager.channel(target)
    if channel is None or await manager.squads.reach_problem(caller, target):
        return None
    if not manager.owner_only(channel, target):
        return WipeCard(CROSS_CHAT_RULE, TARGET_REASON)
    if not manager.owner_only(context.channel, caller):
        return WipeCard(CROSS_CHAT_RULE, ASKER_REASON)
    return None
