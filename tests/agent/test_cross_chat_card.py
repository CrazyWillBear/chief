"""When a schedule or monitor aimed at another chat needs the owner's card."""

from functools import partial

import pytest

from chief.agent.cross_chat_card import (
    ASKER_REASON,
    CROSS_CHAT_RULE,
    NOW_REASON,
    TARGET_REASON,
    WATCH_REASON,
    cross_chat_card,
)
from chief.agent.manager import SessionManager
from chief.agent.wipe_card import EVERY_RUN_REASON
from chief.gate import OwnerCard
from chief.persistence.models import MonitorRow, ScheduleRow, WakeRow
from chief.persistence.store import MessageStore
from chief.policy import owner_audience
from chief.provider.base import ToolCall
from chief.tools import ToolContext
from tests.agent.test_wipe_card import make_manager, schedule_call, wipe_rule

OWNERS = ToolContext("web:agent", "web")
OTHER = ToolContext("web:other", "web")
SHARED = ToolContext("+15557777", "imessage")
FAR = ToolContext("+15558888", "imessage")
TIMERS = pytest.mark.parametrize("tool", ["schedule", "monitor"])


@pytest.fixture
async def manager(store: MessageStore) -> SessionManager:
    """The owner's chats web:agent and web:other, and two with other people in them."""
    for chat in (OWNERS, OTHER, SHARED, FAR):
        await store.ensure_session(chat.thread_key, chat.channel)
    return make_manager(store, partial(owner_audience, owner_handles=()))


def aim(tool: str, action: str, target: str | None = None, **args: str) -> ToolCall:
    args = {"action": action, **args}
    if target is not None:
        args["target_session"] = target
    return ToolCall(id="1", name=tool, arguments=args)


def waking(tool: str, chat: ToolContext, command: str | None = None) -> WakeRow:
    """A stored row that wakes a chat."""
    if tool == "monitor":
        return MonitorRow(wake_channel=chat.channel, wake_thread=chat.thread_key)
    return ScheduleRow(
        wake_channel=chat.channel, wake_thread=chat.thread_key, command=command
    )


# In turn: who calls, which chat the wake is to run in, and the reason for a card.
CROSSINGS = [
    (OWNERS, FAR, TARGET_REASON),
    (SHARED, FAR, TARGET_REASON),
    (SHARED, OTHER, ASKER_REASON),
    (OWNERS, OTHER, None),
]


@TIMERS
@pytest.mark.parametrize(("caller", "target", "reason"), CROSSINGS)
async def test_a_new_timer_for_another_chat_is_carded_when_either_has_others(
    manager: SessionManager,
    tool: str,
    caller: ToolContext,
    target: ToolContext,
    reason: str | None,
) -> None:
    card = await cross_chat_card(
        manager, aim(tool, "create", target.thread_key), caller, None
    )
    assert card == (OwnerCard(CROSS_CHAT_RULE, reason) if reason else None)


@TIMERS
@pytest.mark.parametrize(
    ("caller", "now", "target", "reason"),
    [
        *((caller, caller, target, reason) for caller, target, reason in CROSSINGS),
        (OWNERS, FAR, OWNERS, NOW_REASON),
        (SHARED, OTHER, SHARED, TARGET_REASON),
        (OWNERS, FAR, OTHER, NOW_REASON),
        (OWNERS, OTHER, OWNERS, None),
        (SHARED, SHARED, SHARED, None),
    ],
)
async def test_a_moved_timer_is_carded_when_a_chat_it_leaves_or_joins_has_others(
    manager: SessionManager,
    tool: str,
    caller: ToolContext,
    now: ToolContext,
    target: ToolContext,
    reason: str | None,
) -> None:
    call = aim(tool, "retarget", target.thread_key)
    card = await cross_chat_card(manager, call, caller, waking(tool, now))
    assert card == (OwnerCard(CROSS_CHAT_RULE, reason) if reason else None)


@pytest.mark.parametrize(
    ("caller", "scope", "carded"),
    [
        (SHARED, {}, True),
        (SHARED, {"scope_sender": "+15557777"}, True),
        (SHARED, {"scope_thread": "+15558888"}, True),
        (SHARED, {"scope_thread": "+15557777"}, False),
        (OWNERS, {}, False),
        (OWNERS, {"scope_thread": "+15558888"}, False),
    ],
)
async def test_a_monitor_of_other_chats_is_carded_when_the_chat_it_wakes_has_others(
    manager: SessionManager, caller: ToolContext, scope: dict[str, str], carded: bool
) -> None:
    call = aim("monitor", "create", **scope)
    card = await cross_chat_card(manager, call, caller, None)
    assert card == (OwnerCard(CROSS_CHAT_RULE, WATCH_REASON) if carded else None)


async def test_a_schedule_for_its_own_chat_needs_no_card(
    manager: SessionManager,
) -> None:
    for call in (aim("schedule", "create"), aim("schedule", "create", "+15557777")):
        assert await cross_chat_card(manager, call, SHARED, None) is None


async def test_calls_the_tool_refuses_or_that_aim_nothing_need_no_card(
    manager: SessionManager,
) -> None:
    runs_a_command = waking("schedule", OWNERS, command="ls")
    for call, row in (
        (aim("schedule", "list", "+15558888"), None),
        (aim("schedule", "delete", "+15558888"), None),
        (aim("schedule", "create", "+15550000"), None),  # no such session
        (aim("schedule", "retarget", "+15558888"), None),  # no such schedule
        (aim("schedule", "retarget", "+15558888"), runs_a_command),
        (aim("session", "create", "+15558888"), None),
    ):
        assert await cross_chat_card(manager, call, OWNERS, row) is None


async def test_a_fresh_schedule_that_needs_both_cards_gets_one_with_both_reasons(
    manager: SessionManager,
) -> None:
    call = schedule_call("create", prompt="p", target_session="+15558888", fresh=True)
    card = await wipe_rule(manager)(call, OWNERS)
    assert card is not None
    assert EVERY_RUN_REASON in card.reason and TARGET_REASON in card.reason
