"""When a schedule or monitor aimed at another chat needs the owner's card."""

from functools import partial

import pytest

from chief.agent.cross_chat_card import (
    ASKER_REASON,
    CROSS_CHAT_RULE,
    TARGET_REASON,
    cross_chat_card,
)
from chief.agent.manager import SessionManager
from chief.agent.wipe_card import EVERY_RUN_REASON
from chief.gate import WipeCard
from chief.persistence.store import MessageStore
from chief.policy import owner_audience
from chief.provider.base import ToolCall
from chief.tools import ToolContext
from tests.agent.test_wipe_card import make_manager, schedule_call, wipe_rule

OWNERS = ToolContext("web:agent", "web")
SHARED = ToolContext("+15557777", "imessage")
TIMERS = pytest.mark.parametrize("tool", ["schedule", "monitor"])
ACTIONS = pytest.mark.parametrize("action", ["create", "retarget"])


@pytest.fixture
async def manager(store: MessageStore) -> SessionManager:
    """The owner's chats web:agent and web:other, and two with other people in them."""
    for thread in ("web:agent", "web:other"):
        await store.ensure_session(thread, "web")
    for thread in ("+15557777", "+15558888"):
        await store.ensure_session(thread, "imessage")
    return make_manager(store, partial(owner_audience, owner_handles=()))


def aim(tool: str, action: str, target: object = None) -> ToolCall:
    args = {"action": action, "target_session": target}
    return ToolCall(id="1", name=tool, arguments=args)


@TIMERS
@ACTIONS
async def test_a_timer_between_chats_is_carded_when_either_has_other_people(
    manager: SessionManager, tool: str, action: str
) -> None:
    into = await cross_chat_card(manager, aim(tool, action, "+15558888"), OWNERS)
    assert into == WipeCard(CROSS_CHAT_RULE, TARGET_REASON)
    out_of = await cross_chat_card(manager, aim(tool, action, "web:other"), SHARED)
    assert out_of == WipeCard(CROSS_CHAT_RULE, ASKER_REASON)
    both = await cross_chat_card(manager, aim(tool, action, "+15558888"), SHARED)
    assert both is not None


@TIMERS
@ACTIONS
async def test_a_timer_for_its_own_chat_or_between_owner_chats_needs_no_card(
    manager: SessionManager, tool: str, action: str
) -> None:
    for call, context in (
        (aim(tool, action), OWNERS),
        (aim(tool, action), SHARED),
        (aim(tool, action, "+15557777"), SHARED),
        (aim(tool, action, "web:other"), OWNERS),
    ):
        assert await cross_chat_card(manager, call, context) is None


async def test_calls_that_aim_no_timer_need_no_card(manager: SessionManager) -> None:
    for call in (
        aim("schedule", "list", "+15558888"),
        aim("schedule", "delete", "+15558888"),
        aim("schedule", "create", "+15550000"),  # no such session: the tool refuses it
        aim("session", "create", "+15558888"),
    ):
        assert await cross_chat_card(manager, call, OWNERS) is None


async def test_a_fresh_schedule_that_needs_both_cards_gets_one_with_both_reasons(
    manager: SessionManager,
) -> None:
    call = schedule_call("create", prompt="p", target_session="+15558888", fresh=True)
    card = await wipe_rule(manager)(call, OWNERS)
    assert card is not None
    assert EVERY_RUN_REASON in card.reason and TARGET_REASON in card.reason
