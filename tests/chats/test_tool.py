"""The ``chat_setup`` tool: its one card, its limits, and the packages it tells."""

import asyncio
import logging
from collections.abc import Callable
from functools import partial
from typing import Any

import pytest

from chief.agent.steering import READS_ALL_CHATS, STEERS
from chief.approvals import Approval
from chief.chats.tool import register_chat_tool
from chief.hooks import HookRegistry
from chief.policy import owner_audience
from chief.provider.base import ToolCall
from chief.tools import ToolContext, ToolRegistry
from tests.chats.rig import FAMILY, MAIN, MIA, OWNER, ChatRig

START: dict[str, Any] = {"action": "start", "who": MIA, "name": "Mia"}


class Desk:
    """The tool over the rig, an owner who gives one answer, and what they heard."""

    def __init__(self, rig: ChatRig, answer: Approval = Approval.ONCE) -> None:
        self.answer = answer
        self.cards: list[str] = []
        self.told: list[str] = []
        self.hooks = HookRegistry()
        self._registry = ToolRegistry()
        register_chat_tool(
            self._registry,
            rig.setup,
            ask=self._ask,
            audience=partial(owner_audience, owner_handles=(OWNER,)),
            steerable=rig.manager.tool_sets.steerable,
            hooks=self.hooks,
            hooks_timeout=0.05,
            tell_owner=self._tell,
        )

    async def _ask(
        self, context: ToolContext, question: Callable[[int], str], call: str
    ) -> Approval:
        self.cards.append(question(len(self.cards) + 1))
        return self.answer

    async def _tell(self, text: str) -> None:
        self.told.append(text)

    async def call(self, context: ToolContext | None = None, **arguments: Any) -> str:
        call = ToolCall("1", "chat_setup", arguments)
        return await self._registry.dispatch(call, context or ToolContext(MAIN, "web"))


async def test_one_yes_sets_the_chat_up_and_says_what_was_done(rig: ChatRig) -> None:
    desk = Desk(rig)
    said = await desk.call(**START)
    assert len(desk.cards) == 1
    assert said.startswith("ok:")
    assert MIA in said and "tools: texting" in said
    assert await rig.watches() == [(1, MIA)]
    assert desk.told == []


async def test_the_reply_on_a_moved_monitor_gives_only_its_number(
    rig: ChatRig,
) -> None:
    judge = {"kind": "classifier", "classifier": "triage", "fire_label": "urgent"}
    scope = {"thread_key": MIA}
    await rig.monitors.add({**judge, "instruction": "is it?", "scope": scope}, MAIN)
    desk = Desk(rig)
    said = await desk.call(**START)
    assert "monitor: #1, which now wakes this chat)" in said
    held = ('"watch"', "triage", "urgent", "is it?")
    assert not any(word in said for word in held)
    assert all(word in desk.cards[0] for word in held)


async def test_a_no_changes_nothing(rig: ChatRig) -> None:
    before = await rig.state()
    said = await Desk(rig, Approval.DENY).call(**START)
    assert "did not approve" in said
    assert await rig.state() == before


@pytest.mark.parametrize(
    "context",
    [
        ToolContext("+15550002222", "imessage"),
        ToolContext(FAMILY, "imessage"),
        ToolContext(MAIN, "web", "sub:1"),
    ],
    ids=["person", "group", "subagent"],
)
@pytest.mark.parametrize("action", ["start", "stop"])
async def test_only_the_owners_own_chats_can_use_it(
    rig: ChatRig, context: ToolContext, action: str
) -> None:
    desk = Desk(rig)
    said = await desk.call(context, action=action, who=MIA, name="Mia")
    assert said.startswith("error:")
    assert desk.cards == []
    assert await rig.watches() == []


async def test_a_call_with_no_session_is_refused(rig: ChatRig) -> None:
    desk = Desk(rig)
    call = ToolCall("1", "chat_setup", START)
    assert (await desk._registry.dispatch(call)).startswith("error:")


@pytest.mark.parametrize(
    ("arguments", "problem"),
    [
        ({"action": "start", "who": "nobody"}, "no contact or group"),
        ({"action": "stop", "who": "nobody"}, "no contact or group"),
        ({"action": "pause", "who": MIA}, "start or stop"),
    ],
)
async def test_a_bad_call_is_refused_without_a_card(
    rig: ChatRig, arguments: dict[str, Any], problem: str
) -> None:
    desk = Desk(rig)
    said = await desk.call(**arguments)
    assert said.startswith("error:") and problem in said
    assert desk.cards == []


async def test_packages_speak_on_the_card_and_hear_once_it_is_done(
    rig: ChatRig,
) -> None:
    desk = Desk(rig)
    heard: list[tuple[str, str, bool, bool]] = []

    async def line(
        thread_key: str, name: str, is_group: bool, maker: str | None
    ) -> str:
        return f"will keep notes on {name} for {maker}"

    async def ready(thread_key: str, name: str, is_group: bool) -> None:
        there = await rig.manager.channel(thread_key) is not None
        heard.append((thread_key, name, is_group, there))

    desk.hooks.register_chat_card("notes", line)
    desk.hooks.register_chat_ready("notes", ready)
    await desk.call(action="start", who="Family")
    assert "also: notes: will keep notes on Family for web:main" in desk.cards[0]
    assert heard == [(FAMILY, "Family", True, True)]
    desk.answer = Approval.DENY
    await desk.call(**START)
    assert len(heard) == 1
    # One that is there already copies nothing from the chat that asks.
    await desk.call(action="start", who="Family")
    assert "keep notes on Family for None" in desk.cards[2]


async def test_the_card_warns_of_what_an_existing_chat_has_of_its_own(
    rig: ChatRig,
) -> None:
    await rig.manager.create(MIA, "imessage")
    own = {"tools": {"on": ["shell"]}, "permissions": {"chats": "all"}}
    rig.manager.files.set_limits(MIA, own)
    desk = Desk(rig)
    await desk.call(**START)
    [steer] = [li for li in desk.cards[0].splitlines() if "could steer" in li]
    assert STEERS["shell"] in steer and READS_ALL_CHATS in steer


async def test_a_failed_package_undoes_nothing_and_the_owner_is_told(
    rig: ChatRig,
) -> None:
    desk = Desk(rig)

    async def fails(thread_key: str, name: str, is_group: bool) -> None:
        raise RuntimeError("no")

    desk.hooks.register_chat_ready("notes", fails)
    said = await desk.call(**START)
    assert said.startswith("ok:") and "notes" in said
    assert len(desk.told) == 1 and "notes" in desk.told[0] and "Mia" in desk.told[0]
    assert await rig.watches() == [(1, MIA)]


async def test_a_failed_step_is_an_error_and_no_package_is_told(
    rig: ChatRig, monkeypatch: pytest.MonkeyPatch
) -> None:
    desk = Desk(rig)
    before = await rig.state()

    async def fails(*args: object, **kwargs: object) -> None:
        raise OSError("disk full")

    async def never(thread_key: str, name: str, is_group: bool) -> None:
        raise AssertionError("told of a chat that is not there")

    monkeypatch.setattr(rig.monitors.service, "create", fails)
    desk.hooks.register_chat_ready("notes", never)
    said = await desk.call(**START)
    assert said.startswith("error:") and "all undone" in said
    assert await rig.state() == before


async def test_a_turn_stopped_midway_leaves_a_whole_chat(
    rig: ChatRig, monkeypatch: pytest.MonkeyPatch
) -> None:
    desk = Desk(rig)
    at_monitor, go_on, done = asyncio.Event(), asyncio.Event(), asyncio.Event()
    create = rig.monitors.service.create

    async def slow(**kwargs: Any) -> int:
        at_monitor.set()
        await go_on.wait()
        return await create(**kwargs)

    async def ready(thread_key: str, name: str, is_group: bool) -> None:
        done.set()

    monkeypatch.setattr(rig.monitors.service, "create", slow)
    desk.hooks.register_chat_ready("notes", ready)
    turn = asyncio.create_task(desk.call(**START))
    await at_monitor.wait()
    turn.cancel()
    with pytest.raises(asyncio.CancelledError):
        await turn
    go_on.set()
    await asyncio.wait_for(done.wait(), 5)
    assert await rig.watches() == [(1, MIA)]


async def test_stop_needs_no_card(
    rig: ChatRig, caplog: pytest.LogCaptureFixture
) -> None:
    desk = Desk(rig)
    await desk.call(**START)
    with caplog.at_level(logging.ERROR):
        said = await desk.call(action="stop", who="mia")
    assert "stopped watching Mia" in said
    assert len(desk.cards) == 1
    assert await rig.watches() == []
    assert not caplog.records
