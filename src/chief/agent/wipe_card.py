"""The owner's card for an agent's wipe of a session it did not make.

An agent may wipe a session it made itself, unless the owner has since typed into
it. Any other unguarded session's wipe needs the owner's card. So does a delete of
a session with limits a chat the agent makes would not get back, or with schedules
that the delete would end, and a fresh schedule aimed at such a session, since it
clears that session before every run. The rule also names the card of
``cross_chat_card``.
"""

from collections.abc import Awaitable, Callable
from dataclasses import replace
from functools import partial
from typing import Any

from chief.agent.cross_chat_card import FindRow, cross_chat_card, moved_row
from chief.agent.manager import SessionManager
from chief.agent.seeding import copied_limits
from chief.agent.session_spec import SESSION_SPEC
from chief.agent.tool_sets import ToolSets
from chief.gate import OwnerCard, OwnerRule
from chief.owner import deletable
from chief.persistence.models import ScheduleRow, WakeRow
from chief.persistence.session_files import OWNER_HOLDER
from chief.provider.base import ToolCall
from chief.tools import ToolContext

WIPE_RULE = "session_wipe"
EVERY_RUN_RULE = "fresh_schedule"
SCHEDULE_TOOL = "schedule"  # the name cron registers its tool under
EVERY_RUN_REASON = "the chat is cleared before every run of this schedule"
LIMITS_REASON = (
    "a chat the agent makes again would lack its limits: ask rules, tools the "
    "owner took, or whose messages it may read"
)

# ``_loses_limits`` bound to a daemon's sessions and lists.
_LosesLimits = Callable[[str, str, str], Awaitable[bool]]


def _items(limits: dict[str, Any]) -> set[tuple[str, str]]:
    """The ask rules, hidden globs, owner-held tools and permissions in ``limits``.

    Auto mode is left out: the package that copies a maker's pin sets it on the new
    chat.
    """
    # Any: limits_of has checked the shape of every value.
    items = {("ask", rule) for rule in limits.get("ask", ())}
    items |= {("hidden", glob) for glob in limits.get("mcp", {}).get("hidden", ())}
    off = limits.get("tools", {}).get("off", {})
    items |= set(limits.get("permissions", {}).items())
    return items | {("off", tool) for tool in off if off[tool] == OWNER_HOLDER}


async def _loses_limits(
    manager: SessionManager,
    tool_sets: ToolSets,
    tool_names: Callable[[], list[str]],
    caller: str,
    target: str,
    channel: str,
) -> bool:
    """Say whether a chat ``caller`` makes again would lack ``target``'s limits.

    Only the limits that chat would not get from ``caller`` count, and a tool it
    would offer that ``target``'s own list does not. Settings that cannot be used, or
    a chat ``caller`` may not make, count as losing them.
    """
    files = manager.files
    try:
        held = files.limits_of(target)
        remade: dict[str, Any] = await copied_limits(
            manager, files.limits_of(caller), caller, target, channel
        )
    except OSError:
        return True
    if _items(held) - _items(remade):
        return True
    return tool_sets.offers_more(
        remade.get("tools"),
        target,
        tool_names(),
        other_people=not manager.owner_only(channel, target),
    )


async def _wipe_card(
    manager: SessionManager,
    caller: str,
    target: str,
    loses_limits: _LosesLimits | None,
    keep_commands: bool = False,
) -> OwnerCard | None:
    """The card ``caller`` wiping ``target`` needs, or None for none.

    No card where the tools refuse the wipe or allow it outright: no such session,
    a guarded one, a squad's refusal, or one the caller made and the owner never
    typed into. A delete passes ``loses_limits``, and also gets a card when
    ``target`` has limits a chat the caller makes again would not get, or schedules
    the delete would end or keep (``keep_commands``); the card names both, and the
    delete then takes no schedule the card did not name.
    """
    channel = await manager.channel(target)
    if channel is None:
        return None
    if await manager.shielded(target):
        return None
    if await manager.squads.reach_problem(caller, target, wipes=True):
        return None
    if loses_limits is not None:
        lacks = await loses_limits(caller, target, channel)
        ending = await manager.ending_note([target], keep_commands=keep_commands)
        if lacks or ending.text:
            reasons = (LIMITS_REASON if lacks else "", ending.text)
            named = tuple(ending.ids.get(target, ()))
            return OwnerCard(WIPE_RULE, "\n".join(filter(None, reasons)), named)
    if await manager.made_unasked(target, caller):
        return None
    return OwnerCard(WIPE_RULE)


async def _schedule_card(
    manager: SessionManager, row: WakeRow | None, call: ToolCall, caller: str
) -> OwnerCard | None:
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
        clears = isinstance(row, ScheduleRow) and bool(row.fresh)
    else:
        clears = False
    if clears and await _wipe_card(manager, caller, target, None):
        return OwnerCard(EVERY_RUN_RULE, EVERY_RUN_REASON)
    return None


def session_wipe_rule(
    manager: SessionManager,
    find_row: FindRow,
    tool_sets: ToolSets,
    tool_names: Callable[[], list[str]],
) -> OwnerRule:
    """Build the gate's rule for calls that wipe a session the agent did not make.

    It names the calls that aim a schedule or monitor at another chat too.

    Args:
        manager: The session manager that knows each session's maker and guard.
        find_row: Loads the schedule or monitor a call would move.
        tool_sets: Answers which tools each session is offered, from the real lists.
        tool_names: Every registered tool's name.
    """
    loses_limits = partial(_loses_limits, manager, tool_sets, tool_names)

    async def wipes(
        call: ToolCall, context: ToolContext, row: WakeRow | None
    ) -> OwnerCard | None:
        if call.name == SCHEDULE_TOOL:
            return await _schedule_card(manager, row, call, context.thread_key)
        if call.name != SESSION_SPEC.name:
            return None
        action = call.arguments.get("action")
        thread_key = call.arguments.get("thread_key")
        if action not in ("delete", "clear") or not isinstance(thread_key, str):
            return None
        if action == "delete" and not deletable(thread_key):
            return None  # the tool refuses it
        return await _wipe_card(
            manager,
            context.thread_key,
            thread_key,
            loses_limits if action == "delete" else None,
            keep_commands=call.arguments.get("keep_commands") is True,
        )

    async def rule(call: ToolCall, context: ToolContext) -> OwnerCard | None:
        row = await moved_row(find_row, call)
        wipe = await wipes(call, context, row)
        crossing = await cross_chat_card(manager, call, context, row)
        if wipe is None or crossing is None:
            return wipe or crossing
        return replace(crossing, reason=f"{wipe.reason}; {crossing.reason}")

    return rule
