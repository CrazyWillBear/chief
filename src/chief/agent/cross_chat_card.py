"""The owner's card for a schedule or monitor that ties an agent's chat to another.

It is asked for when people other than the owner are in a chat the call ties together:
the one that calls, the one the wake is to run in, and, for a stored schedule or
monitor, the one it wakes now. A new monitor for a chat with other people in it needs
the card as well when it can watch any other chat.
"""

from collections.abc import Awaitable, Callable

from chief.agent.manager import SessionManager
from chief.gate import OwnerCard
from chief.persistence.models import ScheduleRow, WakeRow
from chief.provider.base import ToolCall
from chief.tools import ToolContext

CROSS_CHAT_RULE = "cross_chat_timer"
TARGET_REASON = "other people are in the chat this would wake"
ASKER_REASON = "other people are in the chat that asks to wake another one"
NOW_REASON = "other people are in the chat this wakes now"
WATCH_REASON = "other people are in the chat this would wake, and it watches others"
TIMER_TOOLS = ("schedule", "monitor")

# What the gate alone says on a card, by tool: what a moved row holds, and the
# schedules a delete would end.
_GATE_ONLY = {
    **dict.fromkeys(TIMER_TOOLS, ("stored",)),
    **dict.fromkeys(("session", "squad"), ("schedules", "shown")),
}

# Loads a stored schedule or monitor, by its tool's name and its id.
FindRow = Callable[[str, int], Awaitable[WakeRow | None]]


async def moved_row(find_row: FindRow, call: ToolCall) -> WakeRow | None:
    """Load the schedule or monitor a call would move, if it moves one that exists.

    Args:
        find_row: Loads a row by its tool's name and its id.
        call: The tool call.
    """
    if call.name not in TIMER_TOOLS or call.arguments.get("action") != "retarget":
        return None
    row_id = call.arguments.get(f"{call.name}_id")
    # The tool refuses any other id.
    return await find_row(call.name, row_id) if isinstance(row_id, int) else None


def argument_refusal(call: ToolCall) -> str | None:
    """Say why a call's arguments get it refused before any card is raised.

    A card shows every argument, so one that the tool would not take, or would ignore,
    could pass for what the gate says is stored.

    Args:
        call: The call as the model made it.
    """
    for name in _GATE_ONLY.get(call.name, ()):
        if name in call.arguments:
            return f"{call.name} takes no argument `{name}`"
    if call.name not in TIMER_TOOLS or call.arguments.get("action") != "retarget":
        return None
    taken = ("action", f"{call.name}_id", "target_session")
    given = [name for name, value in call.arguments.items() if value is not None]
    if extra := [name for name in given if name not in taken]:
        return f"retarget takes only {', '.join(taken)}, not {', '.join(extra)}"
    return None


async def cross_chat_card(
    manager: SessionManager, call: ToolCall, context: ToolContext, row: WakeRow | None
) -> OwnerCard | None:
    """Name the card a call needs for the chats its schedule or monitor ties together.

    Args:
        manager: Knows each chat's channel, and so who is in it.
        call: The tool call.
        context: The chat that makes the call.
        row: The stored schedule or monitor a retarget moves, if there is one.

    Returns:
        The card, or None for a call that stays in its own chat, one between chats of
        the owner's alone, and one the tool itself refuses.
    """
    action = call.arguments.get("action")
    if call.name not in TIMER_TOOLS or action not in ("create", "retarget"):
        return None
    caller = context.thread_key
    if action == "retarget" and (row is None or _refused(manager, caller, row)):
        return None
    target = str(call.arguments.get("target_session") or caller)
    channel = context.channel if target == caller else await manager.channel(target)
    if channel is None or await manager.squads.reach_problem(caller, target):
        return None
    now = caller if row is None else row.wake_thread
    joins_others = not manager.owner_only(channel, target)
    if caller == target == now:
        watches = call.name == "monitor" and action == "create"
        if watches and joins_others and not _watches_only(call, target):
            return OwnerCard(CROSS_CHAT_RULE, WATCH_REASON)
        return None
    if joins_others:
        return OwnerCard(CROSS_CHAT_RULE, TARGET_REASON)
    if not manager.owner_only(context.channel, caller):
        return OwnerCard(CROSS_CHAT_RULE, ASKER_REASON)
    if row is not None and not manager.owner_only(row.wake_channel, now):
        return OwnerCard(CROSS_CHAT_RULE, NOW_REASON)
    return None


def _refused(manager: SessionManager, caller: str, row: WakeRow) -> bool:
    """Whether the tool won't move a row: it runs a command or is closed to them."""
    if isinstance(row, ScheduleRow) and row.command:
        return True
    return row.wake_thread != caller and manager.squads.cut_off(caller)


def _watches_only(call: ToolCall, thread_key: str) -> bool:
    """Whether a new monitor reads one chat alone."""
    return str(call.arguments.get("scope_thread") or "").strip() == thread_key
