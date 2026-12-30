"""The owner's card for an agent's wipe of a session it did not make.

An agent may wipe a session it made itself, unless the owner has since typed into
it. Any other unguarded session's wipe needs the owner's card. So does a delete of
a session with limits a chat the agent makes would not get back, and a fresh
schedule aimed at such a session, since it clears that session before every run.
"""

from collections.abc import Awaitable, Callable
from typing import Any, cast

from chief.agent.manager import SessionManager
from chief.agent.session_spec import SESSION_SPEC
from chief.agent.tool_sets import ToolSets
from chief.gate import WipeCard, WipeRule
from chief.owner import deletable
from chief.persistence.session_files import OWNER_HOLDER, SessionFiles
from chief.provider.base import ToolCall
from chief.tools import ToolContext

WIPE_RULE = "session_wipe"
EVERY_RUN_RULE = "fresh_schedule"
SCHEDULE_TOOL = "schedule"  # the name cron registers its tool under
EVERY_RUN_REASON = "the chat is cleared before every run of this schedule"
LIMITS_REASON = (
    "a chat the agent makes again would lack its limits: ask rules or tools the "
    "owner took"
)

IsFresh = Callable[[Any], Awaitable[bool]]


def _owner_held(off: dict[str, str]) -> set[str]:
    return {tool for tool, holder in off.items() if holder == OWNER_HOLDER}


def _limits(files: SessionFiles, thread: str) -> set[tuple[str, str]] | None:
    """The limits a chat made from ``thread`` copies, one (kind, value) each.

    Auto mode is left out: the package that copies a maker's pin sets it on the new
    chat. None when the chat's settings cannot be used or hold a bad limit, since a
    copy of them is refused.
    """
    try:
        files.limits_of(thread)
    except OSError:
        return None
    items = {("ask", rule) for rule in files.rules(thread, "ask")}
    items |= {("hidden", glob) for glob in files.mcp(thread, "hidden")}
    items |= {("off", tool) for tool in _owner_held(ToolSets(files).off(thread))}
    return items


def _offer(files: SessionFiles, thread: str) -> set[str] | None:
    """The tool names a chat's ``set`` narrows its offer to, None when it has none.

    ``on`` adds names to the reporting tools only under ``set``, so without one the
    chat is not narrowed.
    """
    block = files.tools(thread) or {}
    if "set" not in block:
        return None
    return {str(name) for name in cast(list[str], block.get("on", []))}


def _loses_limits(files: SessionFiles, caller: str, target: str) -> bool:
    """Say whether a chat ``caller`` makes again would lack ``target``'s limits.

    A chat made by ``caller`` copies ``caller``'s limits, so only the ones ``caller``
    lacks count: a ``set`` the caller does not have, or an ``on`` name that the
    caller would offer and ``target`` does not. A ``target`` whose settings cannot be
    used counts as holding limits.
    """
    held = _limits(files, target)
    if held is None:
        return True
    if held - (_limits(files, caller) or set()):
        return True
    offer = _offer(files, target)
    if offer is None:
        return False
    caller_offer = _offer(files, caller)
    return caller_offer is None or bool(caller_offer - offer)


async def _wipe_card(
    manager: SessionManager, caller: str, target: str, *, delete: bool
) -> WipeCard | None:
    """The card ``caller`` wiping ``target`` needs, or None for none.

    No card where the tools refuse the wipe or allow it outright: no such session,
    a guarded one, a squad's refusal, or one the caller made and the owner never
    typed into. A delete also gets a card when ``target`` has limits the caller
    would not copy into a new chat.
    """
    if await manager.channel(target) is None:
        return None
    if await manager.shielded(target):
        return None
    if await manager.squads.reach_problem(caller, target, wipes=True):
        return None
    if delete and _loses_limits(manager.files, caller, target):
        return WipeCard(WIPE_RULE, LIMITS_REASON)
    if await manager.made_unasked(target, caller):
        return None
    return WipeCard(WIPE_RULE)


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
    if clears and await _wipe_card(manager, caller, target, delete=False):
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
        return await _wipe_card(
            manager, context.thread_key, thread_key, delete=action == "delete"
        )

    return rule
