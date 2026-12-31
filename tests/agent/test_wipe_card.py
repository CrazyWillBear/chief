"""When an agent's wipe of a session, or a fresh schedule's, needs the owner's card."""

from collections.abc import Callable
from functools import partial
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy.ext.asyncio import AsyncEngine

from chief.adapters.base import Message
from chief.agent.cross_chat_card import FindRow
from chief.agent.manager import SessionManager
from chief.agent.seeding import create_made
from chief.agent.tool_sets import ToolSets
from chief.agent.wipe_card import (
    EVERY_RUN_REASON,
    EVERY_RUN_RULE,
    LIMITS_REASON,
    WIPE_RULE,
    session_wipe_rule,
)
from chief.approvals import Answer, Approval
from chief.audit import AuditLog
from chief.config.schema import ToolProfile
from chief.cron.service import CronService
from chief.cron.tools import register_cron_tools
from chief.gate import GatedTools, Settle, WipeCard, WipeRule
from chief.gate_cards import Parked
from chief.gate_policy import GatePolicy
from chief.gate_rules import CoreRules
from chief.gate_text import pending_text
from chief.permissions import Permissions
from chief.persistence.db import make_session_factory
from chief.persistence.models import ScheduleRow, WakeRow
from chief.persistence.session_dirs import session_dir
from chief.persistence.session_files import SETTINGS_FILE
from chief.persistence.store import MessageStore
from chief.policy import Audience, owner_audience
from chief.provider.base import SENDER_KEY, ToolCall
from chief.tools import ToolContext, ToolRegistry
from tests.fakes import FakeProvider

AGENT = ToolContext(thread_key="web:agent", channel="web")
TOOLS = ("shell", "web_fetch", "read_file", "send_msg", "finish")
LISTS = {
    "research": ToolProfile(allow=("read_file",)),
    "wide": ToolProfile(allow=("read_file", "web_fetch")),
    "all": ToolProfile(allow=("*",)),
    "mail": ToolProfile(allow=("read_file", "server:mail")),
    "no-mail": ToolProfile(allow=("*",), deny=("mcp_mail_*",)),
}
EVERY_RUN = WipeCard(EVERY_RUN_RULE, EVERY_RUN_REASON)


def make_manager(
    store: MessageStore, audience: Audience | None = None
) -> SessionManager:
    return SessionManager(
        provider=FakeProvider([]),
        tools_factory=lambda thread, channel: ToolRegistry(),
        store=store,
        default_model="default-model",
        system_prompt="s",
        max_concurrent=4,
        audience=audience,
    )


async def no_rows(tool: str, row_id: int) -> WakeRow | None:
    return None


async def schedule_one_is_fresh(tool: str, row_id: int) -> WakeRow | None:
    return ScheduleRow(
        id=row_id,
        description="d",
        spec="@every 60",
        prompt="p",
        wake_channel="web",
        wake_thread="web:agent",
        fresh=row_id == 1,
    )


def wipe_rule(manager: SessionManager, find_row: FindRow = no_rows) -> WipeRule:
    """The rule over the real lists, as boot wires it."""
    return session_wipe_rule(
        manager, find_row, ToolSets(manager.files, LISTS), lambda: list(TOOLS)
    )


async def nothing_fires(message: Message) -> None:
    """Stands in for the dispatcher; no schedule fires in these tests."""


def session_call(action: str, thread: str, **arguments: Any) -> ToolCall:
    args = {"action": action, "thread_key": thread, **arguments}
    return ToolCall(id="1", name="session", arguments=args)


def schedule_call(action: str, **arguments: Any) -> ToolCall:
    return ToolCall(id="1", name="schedule", arguments={"action": action, **arguments})


async def test_an_agent_may_wipe_a_session_it_made_the_owner_never_typed_in(
    store: MessageStore,
) -> None:
    manager = make_manager(store)
    await store.ensure_session("web:mine", "web")
    await manager.set_made_by("web:mine", "web:agent")
    rule = wipe_rule(manager)
    assert await rule(session_call("delete", "web:mine"), AGENT) is None
    assert await rule(session_call("clear", "web:mine"), AGENT) is None


async def test_the_owner_typing_in_a_session_makes_its_wipe_a_card(
    store: MessageStore,
) -> None:
    manager = make_manager(store)
    await store.ensure_session("web:mine", "web")
    await manager.set_made_by("web:mine", "web:agent")
    owner_says = {"role": "user", "content": "hi", SENDER_KEY: "owner"}
    await store.append("web:mine", [owner_says])
    rule = wipe_rule(manager)
    wipe = session_call("delete", "web:mine")
    assert await rule(wipe, AGENT) == WipeCard(WIPE_RULE)


def write_settings(thread: str, text: str) -> None:
    session_dir(thread).mkdir(parents=True, exist_ok=True)
    (session_dir(thread) / SETTINGS_FILE).write_text(text)


async def made_by_agent(
    store: MessageStore, manager: SessionManager, thread: str
) -> None:
    await store.ensure_session(thread, "web")
    await manager.set_made_by(thread, "web:agent")


async def test_deleting_a_session_with_limits_the_agent_lacks_is_carded(
    store: MessageStore,
) -> None:
    manager = make_manager(store)
    await made_by_agent(store, manager, "web:mine")
    write_settings("web:mine", "ask:\n  - web_fetch\n")
    rule = wipe_rule(manager)
    assert await rule(session_call("delete", "web:mine"), AGENT) == WipeCard(
        WIPE_RULE, LIMITS_REASON
    )
    assert await rule(session_call("clear", "web:mine"), AGENT) is None


async def test_limits_the_agent_has_too_get_no_card(store: MessageStore) -> None:
    manager = make_manager(store)
    await made_by_agent(store, manager, "web:mine")
    write_settings("web:agent", "ask:\n  - web_fetch\n")
    write_settings("web:mine", "ask:\n  - web_fetch\n")
    rule = wipe_rule(manager)
    assert await rule(session_call("delete", "web:mine"), AGENT) is None


async def test_owner_held_tools_the_agent_lacks_are_carded(
    store: MessageStore,
) -> None:
    manager = make_manager(store)
    rule = wipe_rule(manager)
    await made_by_agent(store, manager, "web:held")
    write_settings("web:held", "tools:\n  off:\n    shell: owner\n")
    await made_by_agent(store, manager, "web:quiet")
    for thread in ("web:held",):
        wipe = session_call("delete", thread)
        assert await rule(wipe, AGENT) == WipeCard(WIPE_RULE, LIMITS_REASON)


@pytest.mark.parametrize(
    "settings",
    [
        "tools:\n  set: research\n",
        "mcp:\n  hidden:\n    - 'github_*'\n",
        "ask: web_fetch\n",
    ],
    ids=["tools-set", "mcp-hidden", "bad-ask"],
)
async def test_a_chat_with_a_limit_the_agent_lacks_is_carded(
    store: MessageStore, settings: str
) -> None:
    manager = make_manager(store)
    rule = wipe_rule(manager)
    await made_by_agent(store, manager, "web:limited")
    write_settings("web:limited", settings)
    wipe = session_call("delete", "web:limited")
    assert await rule(wipe, AGENT) == WipeCard(WIPE_RULE, LIMITS_REASON)


@pytest.mark.parametrize(
    ("chat", "agent", "carded"),
    [
        # `on` narrows only with `set`; the agent's `on` must not offer more.
        (
            "tools:\n  set: research\n  on:\n    - shell\n    - web_fetch\n",
            "tools:\n  set: research\n  on:\n    - shell\n",
            False,
        ),
        (
            "tools:\n  set: research\n  on:\n    - shell\n",
            "tools:\n  set: research\n  on:\n    - shell\n    - web_fetch\n",
            True,
        ),
        (
            "tools:\n  set: research\n",
            "tools:\n  set: research\n  on:\n    - shell\n",
            True,
        ),
        ("tools:\n  on:\n    - shell\n", None, False),
        # The `on` names say nothing of what the lists offer.
        ("tools: {set: research}\n", "tools: {set: wide}\n", True),
        ("tools: {set: wide}\n", "tools: {set: research}\n", False),
        ("tools: {set: [wide, research]}\n", "tools: {set: wide}\n", False),
        ("tools: {set: nosuch}\n", "tools: {set: research}\n", True),
        # No server registers mcp_mail_* now; one may later.
        ("tools: {set: research}\n", "tools: {set: mail}\n", True),
        ("tools: {set: no-mail}\n", "tools: {set: all}\n", True),
        (
            "tools: {set: research}\n",
            "tools: {set: research, on: [mcp_mail_send]}\n",
            True,
        ),
        # A tool a session took hides no gap the list has.
        (
            "tools: {set: research, off: {web_fetch: 'web:agent'}}\n",
            "tools: {set: wide}\n",
            True,
        ),
        (
            "tools: {set: wide, off: {web_fetch: 'web:agent'}}\n",
            "tools: {set: wide}\n",
            False,
        ),
    ],
    ids=[
        "agent-narrower",
        "agent-wider-on",
        "agent-on-only",
        "on-without-set",
        "agent-wider-list",
        "agent-narrower-list",
        "chat-lists-add-up",
        "chat-unknown-list",
        "server-entry",
        "server-down",
        "server-down-on",
        "taken-off-the-list",
        "taken-only",
    ],
)
async def test_the_chat_offer_is_carded_when_the_agent_would_offer_more(
    store: MessageStore, chat: str, agent: str | None, carded: bool
) -> None:
    manager = make_manager(store)
    rule = wipe_rule(manager)
    await made_by_agent(store, manager, "web:offer")
    write_settings("web:offer", chat)
    if agent is not None:
        write_settings("web:agent", agent)
    result = await rule(session_call("delete", "web:offer"), AGENT)
    assert (result == WipeCard(WIPE_RULE, LIMITS_REASON)) is carded


async def test_narrowing_a_chat_by_hand_makes_its_delete_a_card(
    store: MessageStore,
) -> None:
    manager = make_manager(store)
    rule = wipe_rule(manager)
    write_settings("web:agent", "tools: {set: wide}\n")
    await store.ensure_session("web:agent", "web")
    await create_made(manager, frozenset(), "web:mine", "web", "web:agent", None)
    delete = session_call("delete", "web:mine")
    assert await rule(delete, AGENT) is None
    write_settings("web:mine", "tools: {set: research}\n")
    assert await rule(delete, AGENT) == WipeCard(WIPE_RULE, LIMITS_REASON)


@pytest.mark.parametrize(
    ("chat", "agent", "carded"),
    [
        # Made again it is on texting alone, whatever the agent's own lists offer.
        ("tools: {set: texting}\n", "tools: {set: all, on: [shell]}\n", False),
        ("", None, False),
        ("tools: {set: research}\n", "tools: {set: research}\n", True),
        # The limits it does copy still count.
        (
            "tools: {set: texting, off: {reply: owner}}\n",
            "tools: {set: all, off: {reply: owner}}\n",
            False,
        ),
        ("tools: {set: texting, off: {reply: owner}}\n", None, True),
        ("ask: [send_msg]\n", "ask: [send_msg]\n", False),
        ("ask: [send_msg]\n", None, True),
    ],
    ids=[
        "texting",
        "default",
        "narrower-than-texting",
        "off-copied",
        "off-lost",
        "ask-copied",
        "ask-lost",
    ],
)
async def test_a_chat_with_other_people_is_compared_with_a_fresh_texting_one(
    store: MessageStore, chat: str, agent: str | None, carded: bool
) -> None:
    manager = make_manager(store, partial(owner_audience, owner_handles=()))
    await store.ensure_session("web:agent", "web")
    await store.ensure_session("+15558888", "imessage")
    await manager.set_made_by("+15558888", "web:agent")
    write_settings("+15558888", chat)
    if agent is not None:
        write_settings("web:agent", agent)
    result = await wipe_rule(manager)(session_call("delete", "+15558888"), AGENT)
    assert result == (WipeCard(WIPE_RULE, LIMITS_REASON) if carded else None)


async def test_a_limit_the_agent_also_has_is_not_carded(store: MessageStore) -> None:
    manager = make_manager(store)
    rule = wipe_rule(manager)
    await made_by_agent(store, manager, "web:same")
    write_settings("web:agent", "mcp:\n  hidden:\n    - 'github_*'\n")
    write_settings("web:same", "mcp:\n  hidden:\n    - 'github_*'\n")
    assert await rule(session_call("delete", "web:same"), AGENT) is None


async def test_auto_mode_off_gets_no_card_when_the_agent_made_it_unasked(
    store: MessageStore,
) -> None:
    manager = make_manager(store)
    await made_by_agent(store, manager, "web:temp")
    write_settings("web:temp", "auto: false\n")
    rule = wipe_rule(manager)
    assert await rule(session_call("delete", "web:temp"), AGENT) is None


async def test_the_owner_commanding_a_chat_makes_its_delete_a_card(
    store: MessageStore,
) -> None:
    manager = make_manager(store)
    await made_by_agent(store, manager, "web:temp")
    write_settings("web:temp", "auto: false\n")
    await manager.mark_owner_typed("web:temp")
    rule = wipe_rule(manager)
    assert await rule(session_call("delete", "web:temp"), AGENT) == WipeCard(WIPE_RULE)


async def test_a_session_whose_limits_cannot_be_read_is_carded(
    store: MessageStore,
) -> None:
    manager = make_manager(store)
    await made_by_agent(store, manager, "web:mine")
    write_settings("web:mine", "ask: [\n")
    rule = wipe_rule(manager)
    assert await rule(session_call("delete", "web:mine"), AGENT) == WipeCard(
        WIPE_RULE, LIMITS_REASON
    )


async def test_a_session_nobody_recorded_as_made_is_carded(
    store: MessageStore,
) -> None:
    manager = make_manager(store)
    await store.ensure_session("web:old", "web")
    rule = wipe_rule(manager)
    assert await rule(session_call("delete", "web:old"), AGENT) == WipeCard(WIPE_RULE)


async def test_a_session_another_agent_made_is_carded(store: MessageStore) -> None:
    manager = make_manager(store)
    await store.ensure_session("web:mine", "web")
    await manager.set_made_by("web:mine", "web:someone-else")
    rule = wipe_rule(manager)
    assert await rule(session_call("clear", "web:mine"), AGENT) == WipeCard(WIPE_RULE)


async def test_a_guarded_session_gets_no_card_because_the_wipe_is_refused(
    store: MessageStore,
) -> None:
    manager = make_manager(store)
    await store.ensure_session("web:mine", "web")
    await manager.set_made_by("web:mine", "web:agent")
    await manager.set_shielded("web:mine", True)
    rule = wipe_rule(manager)
    assert await rule(session_call("delete", "web:mine"), AGENT) is None


async def test_only_a_wipe_of_an_existing_session_is_considered(
    store: MessageStore,
) -> None:
    manager = make_manager(store)
    rule = wipe_rule(manager)
    assert await rule(session_call("delete", "web:missing"), AGENT) is None
    assert await rule(session_call("list", "web:missing"), AGENT) is None
    other = ToolCall(id="1", name="shell", arguments={"action": "delete"})
    assert await rule(other, AGENT) is None


async def test_a_recycled_name_does_not_inherit_the_right_to_wipe(
    store: MessageStore,
) -> None:
    manager = make_manager(store)
    await store.ensure_session("web:agent", "web")
    await store.ensure_session("web:mine", "web")
    await manager.set_made_by("web:mine", "web:agent")
    await manager.delete("web:agent")
    await store.ensure_session("web:agent", "web")
    rule = wipe_rule(manager)
    assert await rule(session_call("delete", "web:mine"), AGENT) == WipeCard(WIPE_RULE)


async def test_a_fresh_schedule_at_an_owner_chat_needs_the_owners_card(
    store: MessageStore,
) -> None:
    manager = make_manager(store)
    await store.ensure_session("web:owner", "web")
    rule = wipe_rule(manager)
    aimed = schedule_call("create", prompt="p", target_session="web:owner", fresh=True)
    assert await rule(aimed, AGENT) == EVERY_RUN


async def test_a_fresh_schedule_at_a_chat_the_agent_made_unasked_needs_no_card(
    store: MessageStore,
) -> None:
    manager = make_manager(store)
    await store.ensure_session("web:mine", "web")
    await manager.set_made_by("web:mine", "web:agent")
    rule = wipe_rule(manager)
    aimed = schedule_call("create", prompt="p", target_session="web:mine", fresh=True)
    assert await rule(aimed, AGENT) is None


async def test_a_fresh_schedule_at_a_guarded_chat_needs_no_card(
    store: MessageStore,
) -> None:
    manager = make_manager(store)
    await store.ensure_session("web:safe", "web")
    await manager.set_shielded("web:safe", True)
    rule = wipe_rule(manager)
    aimed = schedule_call("create", prompt="p", target_session="web:safe", fresh=True)
    assert await rule(aimed, AGENT) is None


async def test_a_fresh_schedule_that_clears_its_own_chat_needs_no_card(
    store: MessageStore,
) -> None:
    manager = make_manager(store)
    await store.ensure_session("web:agent", "web")
    rule = wipe_rule(manager)
    own = schedule_call("create", prompt="p", fresh=True)
    assert await rule(own, AGENT) is None


async def test_a_schedule_that_does_not_clear_needs_no_card(
    store: MessageStore,
) -> None:
    manager = make_manager(store)
    await store.ensure_session("web:owner", "web")
    rule = wipe_rule(manager)
    plain = schedule_call("create", prompt="p", target_session="web:owner")
    assert await rule(plain, AGENT) is None


async def test_retargeting_a_fresh_schedule_to_an_owner_chat_needs_the_card(
    store: MessageStore,
) -> None:
    manager = make_manager(store)
    await store.ensure_session("web:owner", "web")
    rule = wipe_rule(manager, schedule_one_is_fresh)
    fresh = schedule_call("retarget", schedule_id=1, target_session="web:owner")
    assert await rule(fresh, AGENT) == EVERY_RUN
    plain = schedule_call("retarget", schedule_id=2, target_session="web:owner")
    assert await rule(plain, AGENT) is None


async def test_retargeting_a_fresh_schedule_to_the_callers_own_chat_needs_no_card(
    store: MessageStore,
) -> None:
    manager = make_manager(store)
    await store.ensure_session("web:agent", "web")
    rule = wipe_rule(manager, schedule_one_is_fresh)
    to_default = schedule_call("retarget", schedule_id=1)
    assert await rule(to_default, AGENT) is None
    to_own = schedule_call("retarget", schedule_id=1, target_session="web:agent")
    assert await rule(to_own, AGENT) is None


async def test_the_gate_holds_a_fresh_schedule_until_the_owner_says_yes(
    store: MessageStore, engine: AsyncEngine, tmp_path: Path
) -> None:
    manager = make_manager(store)
    await store.ensure_session("web:owner", "web")
    owner_says = {"role": "user", "content": "hi", SENDER_KEY: "owner"}
    await store.append("web:owner", [owner_says])
    cron = CronService(make_session_factory(engine), nothing_fires, None)
    registry = ToolRegistry()
    register_cron_tools(registry, cron)
    settles: list[Settle] = []

    async def park(
        context: ToolContext,
        question: Callable[[int], str],
        settle: Settle,
        notice: str,
        call: str,
    ) -> Parked:
        settles.append(settle)
        return Parked(1, held=False)

    async def ask(
        context: ToolContext, question: Callable[[int], str], call: str
    ) -> Approval:
        raise AssertionError("a parking gate never blocks on a card")

    gated = GatedTools(
        registry=registry,
        policy=GatePolicy(never=frozenset(), approved=set(), rules=CoreRules()),
        audit=AuditLog(tmp_path / "audit.jsonl"),
        context=AGENT,
        ask=ask,
        park=park,
        wipe_rule=wipe_rule(manager, lambda _tool, row_id: cron.find(row_id)),
    )
    call = schedule_call(
        "create",
        description="d",
        spec="@every 60",
        prompt="p",
        target_session="web:owner",
        fresh=True,
    )

    assert await gated.dispatch(call) == pending_text(1, EVERY_RUN_REASON)
    assert await cron.list_enabled() == []
    await settles[0](1, Answer(Approval.DENY))
    assert await cron.list_enabled() == []

    await gated.dispatch(call)
    await settles[1](1, Answer(Approval.ONCE))
    [row] = await cron.list_enabled()
    assert (row.wake_thread, row.fresh) == ("web:owner", True)


@pytest.mark.parametrize(
    ("mine", "agent", "carded"),
    [
        ("permissions: {chats: own}", "", True),
        ("permissions: {chats: own}", "permissions: {chats: own}", False),
        ("", "", False),
        ("permissions: {chats: all}", "", False),
        ("tools: {set: some}", "tools: {set: same-tools-all-chats}", True),
        ("tools: {set: same-tools-all-chats}", "tools: {set: some}", False),
    ],
)
async def test_deleting_a_session_that_reads_fewer_chats_is_carded(
    store: MessageStore, mine: str, agent: str, carded: bool
) -> None:
    manager = make_manager(store)
    await made_by_agent(store, manager, "web:mine")
    write_settings("web:mine", mine)
    write_settings("web:agent", agent)
    lists = {
        "some": ToolProfile(allow=("shell",)),
        "same-tools-all-chats": ToolProfile(("shell",), (), Permissions("all")),
    }
    rule = session_wipe_rule(
        manager,
        no_rows,
        ToolSets(manager.files, lists),
        lambda: list(TOOLS),
    )
    expected = WipeCard(WIPE_RULE, LIMITS_REASON) if carded else None
    assert await rule(session_call("delete", "web:mine"), AGENT) == expected


async def test_deleting_a_session_whose_schedules_would_end_is_carded_with_them(
    store: MessageStore, cron: CronService
) -> None:
    manager = make_manager(store)
    await made_by_agent(store, manager, "web:mine")
    await cron.create(
        description="digest",
        spec="@every 60",
        wake_channel="web",
        wake_thread="web:mine",
        prompt="p",
    )
    ending = await manager.ending_note(["web:mine"])
    rule = wipe_rule(manager)
    assert ending.text.startswith("web:mine's schedules end with it:")
    assert await rule(session_call("delete", "web:mine"), AGENT) == WipeCard(
        WIPE_RULE, ending.text, tuple(ending.ids["web:mine"])
    )
    assert await rule(session_call("clear", "web:mine"), AGENT) is None


async def test_deleting_a_session_with_commands_names_them_as_ending(
    store: MessageStore, cron: CronService
) -> None:
    manager = make_manager(store)
    await made_by_agent(store, manager, "web:mine")
    await cron.create(
        description="backup",
        spec="@every 60",
        wake_channel="web",
        wake_thread="web:mine",
        command="ls",
    )
    ending = await manager.ending_note(["web:mine"])
    assert ending.text.startswith("web:mine's scheduled commands end with it:")
    assert await wipe_rule(manager)(session_call("delete", "web:mine"), AGENT) == (
        WipeCard(WIPE_RULE, ending.text, tuple(ending.ids["web:mine"]))
    )


async def test_keeping_commands_cards_them_as_staying(
    store: MessageStore, cron: CronService
) -> None:
    manager = make_manager(store)
    await made_by_agent(store, manager, "web:mine")
    await cron.create(
        description="backup",
        spec="@every 60",
        wake_channel="web",
        wake_thread="web:mine",
        command="ls",
    )
    ending = await manager.ending_note(["web:mine"], keep_commands=True)
    assert ending.text.startswith("web:mine's scheduled commands stay:")
    kept = session_call("delete", "web:mine", keep_commands=True)
    assert await wipe_rule(manager)(kept, AGENT) == WipeCard(
        WIPE_RULE, ending.text, tuple(ending.ids["web:mine"])
    )


async def test_limits_and_schedules_that_would_end_share_one_card(
    store: MessageStore, cron: CronService
) -> None:
    manager = make_manager(store)
    await made_by_agent(store, manager, "web:mine")
    write_settings("web:mine", "ask:\n  - web_fetch\n")
    await cron.create(
        description="digest",
        spec="@every 60",
        wake_channel="web",
        wake_thread="web:mine",
        prompt="p",
    )
    ending = await manager.ending_note(["web:mine"])
    rule = wipe_rule(manager)
    assert await rule(session_call("delete", "web:mine"), AGENT) == WipeCard(
        WIPE_RULE,
        f"{LIMITS_REASON}\n{ending.text}",
        tuple(ending.ids["web:mine"]),
    )
