"""The owner's card for an agent's wipe of a session it did not make.

An agent may wipe a session it made itself, unless the owner has since typed into
it. Any other unguarded session's wipe needs the owner's card. So does a fresh
schedule aimed at such a session, since it clears that session before every run.
"""

from collections.abc import Awaitable, Callable
from typing import Any

from chief.agent.manager import SessionManager
from chief.agent.session_spec import SESSION_SPEC
from chief.gate import WipeCard, WipeRule
from chief.owner import deletable
from chief.provider.base import ToolCall
from chief.tools import ToolContext

WIPE_RULE = "session_wipe"
EVERY_RUN_RULE = "fresh_schedule"
SCHEDULE_TOOL = "schedule"  # the name cron registers its tool under
EVERY_RUN_REASON = "the chat is cleared before every run of this schedule"

IsFresh = Callable[[Any], Awaitable[bool]]


async def _wipe_needs_card(manager: SessionManager, caller: str, target: str) -> bool:
    """Say whether ``caller`` wiping ``target`` needs the owner's card.

    No card where the tools refuse the wipe or allow it outright: no such session,
    a guarded one, a squad's refusal, or one the caller made and the owner never
    typed into.
    """
    if await manager.channel(target) is None:
        return False
    if await manager.shielded(target):
        return False
    if await manager.squads.reach_problem(caller, target, wipes=True):
        return False
    return not await manager.made_unasked(target, caller)


async def _schedule_card(
    manager: SessionManager, is_fresh: IsFresh, call: ToolCall, caller: str
) -> WipeCard | None:
    """The card a ``schedule`` call that clears its target needs, if any."""
    target = call.arguments.get("target_session") or caller
    if not isinstance(target, str) or target == caller:
        # The tool refuses a fresh schedule aimed at its own chat: no clear.
        return None
    action = call.arguments.get("action")
    if action == "create":
        command = call.arguments.get("command")
        clears = call.arguments.get("fresh") is True and not command
    elif action == "retarget":
        clears = await is_fresh(call.arguments.get("schedule_id"))
    else:
        clears = False
    if clears and await _wipe_needs_card(manager, caller, target):
        return WipeCard(EVERY_RUN_RULE, EVERY_RUN_REASON)
    return None


def session_wipe_rule(manager: SessionManager, is_fresh: IsFresh) -> WipeRule:
    """Build the gate's rule for calls that wipe a session the agent did not make.

    Args:
        manager: The session manager that knows each session's maker and guard.
        is_fresh: Whether an enabled schedule id wipes its target before each fire.
    """

    async def rule(call: ToolCall, context: ToolContext) -> WipeCard | None:
        if call.name == SCHEDULE_TOOL:
            return await _schedule_card(manager, is_fresh, call, context.thread_key)
        if call.name != SESSION_SPEC.name:
            return None
        action = call.arguments.get("action")
        thread_key = call.arguments.get("thread_key")
        if action not in ("delete", "clear") or not isinstance(thread_key, str):
            return None
        if action == "delete" and not deletable(thread_key):
            return None  # the tool refuses it
        if await _wipe_needs_card(manager, context.thread_key, thread_key):
            return WipeCard(WIPE_RULE)
        return None

    return rule
