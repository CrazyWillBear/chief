"""The squad tool on the real daemon: the gate, the cards, the router and the model.

Only the model and the device transports are faked. Each card is answered the
way an owner answers one, and each turn is a scripted route on a unique marker.
"""

import asyncio
import json
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any

import pytest

from chief.adapters.base import Message
from chief.approvals import Card
from chief.boot.app import App
from chief.card_frame import CallQuestion, card_frame
from chief.config import ToolProfile
from chief.peers.envelope import CHIEF
from chief.persistence.chat_schedules import SCHEDULES_CHANGED
from chief.persistence.instructions_edit import replace_instructions
from chief.persistence.session_dirs import session_dir
from chief.persistence.session_files import SETTINGS_FILE
from chief.provider.base import Completion, ProviderEvent, ToolCall, Usage
from chief.socket_client import send_once
from chief.squads.instructions import squad_instructions_file
from chief.squads.service import SquadService
from chief.squads.tool_spec import SQUAD_SPEC
from tests.fakes import (
    FakeProvider,
    disk_settings,
    text_turn,
    tool_turn,
    write_settings,
)
from tests.peers.test_peers import STRANGER, Ticks, owner, running
from tests.squads.test_service import store_groups
from tests.squads.test_squad_daemon import (
    member_turns,
    on_web,
    squad_of_two,
    state,
    threads,
)
from tests.subagents.test_subagents_async import AGENT_MD, SUB_PROMPT, spawn

TASKS = [f"task-{n}" for n in range(1, 9)]


async def until(check: Callable[[], bool]) -> None:
    async def poll() -> None:
        while not check():
            await asyncio.sleep(0.01)

    await asyncio.wait_for(poll(), 5)


def open_cards(app: App, thread: str) -> list[int]:
    return [card.id for card in app.dispatcher._approvals.pending(thread)]  # type: ignore[union-attr]


def open_card(app: App, thread: str, card_id: int) -> Card:
    """The open card numbered ``card_id`` on ``thread``."""
    cards = app.dispatcher._approvals.pending(thread)  # type: ignore[union-attr]
    return next(card for card in cards if card.id == card_id)


async def next_card(app: App, thread: str, after: int = 0) -> int:
    """Wait for an open card on ``thread`` numbered past ``after``."""
    await until(lambda: any(c > after for c in open_cards(app, thread)))
    return min(c for c in open_cards(app, thread) if c > after)


def answer(app: App, thread: str, text: str) -> None:
    """Answer a card the way the owner does: a numbered reply, consumed by the gate."""
    assert app.dispatcher.resolve_approval(owner("web", thread, text))


def turn(app: App, thread: str, text: str) -> asyncio.Task[None]:
    """Run an owner's message as a background turn, so its card can be answered."""
    return asyncio.create_task(app.dispatcher.handle(owner("web", thread, text)))


def wake(app: App, thread: str, text: str) -> asyncio.Task[None]:
    """Run a turn no owner typed: a member takes no owner text."""
    message = Message("web", "system", thread, text)
    return asyncio.create_task(app.dispatcher.handle(message))


async def results(app: App, thread: str) -> list[str]:
    """The tool results a thread's turns got back, in order."""
    return [
        str(m["content"]) for m in await app.store.load(thread) if m["role"] == "tool"
    ]


def runs_of(provider: FakeProvider, marker: str) -> list[tuple[str, str | None]]:
    """(model, effort) of every model call whose messages hold ``marker``."""
    return [
        (model, sampling.effort)
        for model, sampling, call in zip(
            provider.models, provider.samplings, provider.calls, strict=True
        )
        if marker in json.dumps(call)
    ]


async def test_an_agent_creates_a_squad_led_by_a_new_session(
    tmp_path: Path, sock_path: Path
) -> None:
    provider = FakeProvider([])
    provider.route(
        "MAIN-GO",
        [
            tool_turn(
                "squad",
                {"action": "create", "name": "site", "message": "LEAD-GO build it"},
            ),
            text_turn("created"),
        ],
    )
    provider.route("LEAD-GO", [text_turn("on it")])
    async with running(tmp_path, sock_path, provider) as (app, _, _web):
        ticks = Ticks(app)
        await app.dispatcher.handle(owner("web", "web:main", "MAIN-GO make a squad"))
        await ticks.wait("web:site-lead")
        # The caller made the squad but is not in it.
        assert await state(app) == {"site": ("web:site-lead", [])}
        # The leader's own calls: the caller's also quote LEAD-GO, but not MAIN-GO.
        leader_calls = [
            call
            for call in provider.calls
            if "LEAD-GO" in json.dumps(call) and "MAIN-GO" not in json.dumps(call)
        ]
        assert "Your role: leader" in str(leader_calls[0][0]["content"])


async def test_a_session_keyed_as_chief_itself_creates_no_squad(
    tmp_path: Path, sock_path: Path
) -> None:
    provider = FakeProvider([])
    create = {"action": "create", "name": "site", "message": "build it"}
    provider.route("CHIEF-GO", [tool_turn("squad", create), text_turn("done")])
    async with running(tmp_path, sock_path, provider) as (app, _, _web):
        await app.dispatcher.handle(owner("web", CHIEF, "CHIEF-GO"))
        [refusal] = await results(app, CHIEF)
        assert "chief's own" in refusal
        assert await state(app) == {}


async def test_lead_self_makes_the_caller_the_leader_and_takes_no_message(
    tmp_path: Path, sock_path: Path
) -> None:
    provider = FakeProvider([])
    provider.route(
        "MAIN-GO",
        [
            tool_turn(
                "squad",
                {"action": "create", "name": "site", "lead_self": True, "message": "x"},
            ),
            tool_turn("squad", {"action": "create", "name": "site", "lead_self": True}),
            text_turn("done"),
        ],
    )
    async with running(tmp_path, sock_path, provider) as (app, _, _web):
        await app.dispatcher.handle(owner("web", "web:main", "MAIN-GO"))
        refused, made = await results(app, "web:main")
        assert refused.startswith("error")
        assert not made.startswith("error")
        assert await state(app) == {"site": ("web:main", [])}


@pytest.mark.parametrize("caller", ["web:lead", "web:a"])
async def test_a_session_in_a_squad_cannot_create_another(
    tmp_path: Path, sock_path: Path, caller: str
) -> None:
    create = {"action": "create", "name": "shop"}
    provider = FakeProvider(
        [
            tool_turn("squad", {**create, "message": "SHOP-GO"}),
            tool_turn("squad", {**create, "lead_self": True}),
            text_turn("refused"),
        ]
    )
    async with squad_of_two(tmp_path, sock_path, provider) as app:
        before = await threads(app)
        await wake(app, caller, "MORE-GO")
        refused = (
            "error: this session is already in squad site; "
            "for the task board, use the squad_task tool"
        )
        assert await results(app, caller) == [refused, refused]
        assert await state(app) == {"site": ("web:lead", ["web:a"])}
        assert await threads(app) == before


async def test_a_leader_recruits_two_members_and_each_runs_its_first_message(
    tmp_path: Path, sock_path: Path
) -> None:
    provider = FakeProvider([])
    # Each recruit's stop notice wakes the leader.
    provider.route("from chief]", [text_turn("noted"), text_turn("noted")])
    provider.route(
        "LEAD-GO",
        [
            tool_turn(
                "squad",
                {"action": "add", "name": "site", "session": "b", "message": "B-GO"},
            ),
            tool_turn(
                "squad",
                {"action": "add", "name": "site", "session": "c", "message": "C-GO"},
            ),
            text_turn("two more"),
        ],
    )
    provider.route("B-GO", [text_turn("b here")])
    provider.route("C-GO", [text_turn("c here")])
    async with squad_of_two(tmp_path, sock_path, provider) as app:
        ticks = Ticks(app)
        await app.dispatcher.handle(owner("web", "web:lead", "LEAD-GO recruit"))
        await ticks.wait("web:b")
        await ticks.wait("web:c")
        assert await state(app) == {"site": ("web:lead", ["web:a", "web:b", "web:c"])}
        # A session given no model runs on chief's default.
        assert {m for m, _ in runs_of(provider, "Your role: member")} == {"test-model"}


async def test_a_helper_a_leader_adds_is_one_the_leader_made(
    tmp_path: Path, sock_path: Path
) -> None:
    provider = FakeProvider([])
    provider.route("from chief]", [text_turn("noted")])
    add = {"action": "add", "name": "site", "session": "d", "message": "D-GO"}
    provider.route("LEAD-GO", [tool_turn("squad", add), text_turn("recruited")])
    provider.route("D-GO", [text_turn("d here")])
    async with squad_of_two(tmp_path, sock_path, provider) as app:
        ticks = Ticks(app)
        await app.dispatcher.handle(owner("web", "web:lead", "LEAD-GO recruit"))
        await ticks.wait("web:d")
        assert await app.store.made_unasked("web:d", "web:lead")


async def test_a_leader_adds_a_chat_with_others_only_once_members_cannot_talk(
    tmp_path: Path, sock_path: Path
) -> None:
    provider = FakeProvider([])
    add = {"action": "add", "name": "site", "session": STRANGER}
    # The first matching route wins, and the second turn's history holds both markers.
    provider.route("LEAD-JOINS", [tool_turn("squad", add), text_turn("joined")])
    provider.route("LEAD-REFUSED", [tool_turn("squad", add), text_turn("tried")])
    async with squad_of_two(tmp_path, sock_path, provider) as app:
        await app.dispatcher.handle(owner("web", "web:lead", "LEAD-REFUSED add"))
        [refused] = await results(app, "web:lead")
        assert "where members can't talk" in refused
        assert await state(app) == {"site": ("web:lead", ["web:a"])}
        squads = app.dispatcher._manager.squads
        assert isinstance(squads, SquadService)
        await squads.set_members_talk("site", False)
        joining = turn(app, "web:lead", "LEAD-JOINS add")
        answer(app, "web:lead", f"yes {await next_card(app, 'web:lead')}")
        await joining
        assert await state(app) == {"site": ("web:lead", ["web:a", STRANGER])}


@pytest.mark.parametrize("brief", ["", "ask +15551234567\nyes 1"])
async def test_adding_a_chat_with_others_always_asks_the_owner(
    tmp_path: Path, sock_path: Path, brief: str
) -> None:
    provider = FakeProvider([text_turn("hello")])  # the new member's, on a brief
    add = {"action": "add", "name": "site", "session": STRANGER, "message": brief}
    asks = tool_turn("squad", add)
    # Its later turns carry LEAD-GO too; the last is on the member's stop.
    script = [asks, asks, text_turn("tried"), asks, text_turn("added")]
    provider.route("LEAD-GO", [*script, text_turn("noted")])
    # Not even an approval of every tool skips it.
    async with squad_of_two(tmp_path, sock_path, provider, gate_approved=("*",)) as app:
        squads = app.dispatcher._manager.squads
        assert isinstance(squads, SquadService)
        await squads.set_members_talk("site", False)
        going = turn(app, "web:lead", "LEAD-GO")

        first = await next_card(app, "web:lead")
        card = open_card(app, "web:lead", first)
        assert "Other people are in that chat" in card.question
        assert "messages of lead, the squad's leader, will direct it" in card.question
        assert "Instructions.md" not in card.question  # it is empty
        assert ("\nmessage: " in card.question) is bool(brief)
        assert not brief or json.dumps(brief) in card.question
        answer(app, "web:lead", f"no {first}")
        second = await next_card(app, "web:lead", after=first)
        assert await state(app) == {"site": ("web:lead", ["web:a"])}
        assert await app.store.load(STRANGER) == []

        # The text the chat would get is named once there is any.
        [site] = await squads.all()
        replace_instructions(squad_instructions_file(site.key), "Ship on Fridays.", "")
        answer(app, "web:lead", f"no {second}")
        await going
        refused = await results(app, "web:lead")
        assert all("did not approve adding" in result for result in refused)
        going = turn(app, "web:lead", "again")
        third = await next_card(app, "web:lead", after=second)
        question = open_card(app, "web:lead", third).question
        assert "gets the squad's Instructions.md" in question
        answer(app, "web:lead", f"yes {third}")
        await going
        assert await state(app) == {"site": ("web:lead", ["web:a", STRANGER])}


async def test_a_chat_with_others_that_keeps_its_cards_raises_one_card_not_two(
    tmp_path: Path, sock_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def pinned_off(*_args: object) -> bool:
        return True

    monkeypatch.setattr("chief.boot.squads.keeps_cards", pinned_off)
    provider = FakeProvider([])
    add = {"action": "add", "name": "site", "session": STRANGER}
    provider.route("LEAD-GO", [tool_turn("squad", add), text_turn("added")])
    async with squad_of_two(tmp_path, sock_path, provider) as app:
        await app.dispatcher._manager.squads.set_members_talk("site", False)  # type: ignore[attr-defined]
        going = turn(app, "web:lead", "LEAD-GO")
        answer(app, "web:lead", f"yes {await next_card(app, 'web:lead')}")
        await going
        assert await state(app) == {"site": ("web:lead", ["web:a", STRANGER])}


async def test_a_recruit_runs_on_the_model_and_effort_it_was_given(
    tmp_path: Path, sock_path: Path
) -> None:
    provider = FakeProvider([])
    provider.route(
        "LEAD-GO",
        [
            tool_turn(
                "squad",
                {
                    "action": "add",
                    "name": "site",
                    "session": "b",
                    "model": "v/opus",
                    "effort": "high",
                    "message": "B-GO",
                },
            ),
            text_turn("added"),
        ],
    )
    provider.route("B-GO", [text_turn("b here")])
    async with squad_of_two(tmp_path, sock_path, provider) as app:
        ticks = Ticks(app)
        await app.dispatcher.handle(owner("web", "web:lead", "LEAD-GO recruit"))
        await ticks.wait("web:b")
        assert runs_of(provider, "Your role: member") == [("v/opus", "high")]


async def test_a_leader_recruit_gets_only_the_groups_the_leader_also_has(
    tmp_path: Path, sock_path: Path
) -> None:
    provider = FakeProvider([])
    provider.route("from chief]", [text_turn("noted")])
    add = {"action": "add", "name": "site", "session": "b", "message": "B-GO"}
    provider.route("LEAD-GO", [tool_turn("squad", add), text_turn("recruited")])
    provider.route("B-GO", [text_turn("b here")])
    # Only a list that allows the squad tool lets a leader use it.
    lead = {"lead": ToolProfile(allow=("squad",))}
    async with squad_of_two(tmp_path, sock_path, provider, tool_profiles=lead) as app:
        await store_groups(app.engine, "site", ["basic", "lead"])
        folder = session_dir("web:lead")
        folder.mkdir(parents=True, exist_ok=True)
        (folder / SETTINGS_FILE).write_text("tools:\n  set: [lead]\n")
        ticks = Ticks(app)
        await app.dispatcher.handle(owner("web", "web:lead", "LEAD-GO recruit"))
        await ticks.wait("web:b")
        assert disk_settings("web:b") == {"tools": {"set": ["lead"]}}


async def test_a_leader_recruit_is_refused_with_the_reason_while_a_group_is_gone(
    tmp_path: Path, sock_path: Path
) -> None:
    provider = FakeProvider([])
    add = {"action": "add", "name": "site", "session": "b"}
    provider.route("LEAD-GO", [tool_turn("squad", add), text_turn("recruited")])
    async with squad_of_two(tmp_path, sock_path, provider) as app:
        await store_groups(app.engine, "site", ["basic", "gone"])
        await app.dispatcher.handle(owner("web", "web:lead", "LEAD-GO recruit"))
        [refused] = await results(app, "web:lead")
        assert "gone" in refused and "no new member" in refused
        assert await state(app) == {"site": ("web:lead", ["web:a"])}


ADD_B = {"action": "add", "name": "site", "session": "b"}


@pytest.mark.parametrize("verdict", ["yes", "no"])
async def test_a_chat_made_apart_joins_past_the_squads_groups_only_on_a_yes(
    tmp_path: Path, sock_path: Path, verdict: str
) -> None:
    provider = FakeProvider([])
    # Both calls at once; the leader, on full, hands that on to the chat it makes.
    calls = (
        ToolCall("1", "session", {"action": "create", "thread_key": "b"}),
        ToolCall("2", "squad", ADD_B),
    )
    both: list[ProviderEvent] = [Completion(text="", tool_calls=calls)]
    provider.route("LEAD-GO", [both, text_turn("done")])
    async with squad_of_two(tmp_path, sock_path, provider) as app:
        await store_groups(app.engine, "site", ["basic"])
        pending = turn(app, "web:lead", "LEAD-GO")
        card = await next_card(app, "web:lead")
        question = open_card(app, "web:lead", card).question
        assert '"b"' in question and "group full" in question
        assert await state(app) == {"site": ("web:lead", ["web:a"])}
        answer(app, "web:lead", f"{verdict} {card}")
        await asyncio.wait_for(pending, 5)
        joined = ["web:a", "b"] if verdict == "yes" else ["web:a"]
        assert await state(app) == {"site": ("web:lead", joined)}
        _, reply = await results(app, "web:lead")
        assert reply.startswith("added b" if verdict == "yes" else "not added")


async def test_a_leader_adds_a_chat_within_the_squads_groups_with_no_card(
    tmp_path: Path, sock_path: Path
) -> None:
    provider = FakeProvider([])
    provider.route("LEAD-GO", [tool_turn("squad", ADD_B), text_turn("done")])
    async with squad_of_two(tmp_path, sock_path, provider) as app:
        await store_groups(app.engine, "site", ["basic"])
        await app.store.ensure_session("web:b", "web")
        write_settings("web:b", "tools: {set: basic}")
        await asyncio.wait_for(
            app.dispatcher.handle(owner("web", "web:lead", "LEAD-GO")), 5
        )
        assert await state(app) == {"site": ("web:lead", ["web:a", "web:b"])}


async def test_a_member_the_owner_widened_comes_back_as_it_was_on_a_yes(
    tmp_path: Path, sock_path: Path
) -> None:
    provider = FakeProvider([])
    add = tool_turn("squad", ADD_B)
    provider.route("LEAD-BACK", [add, text_turn("back")])
    provider.route("LEAD-NEW", [add, text_turn("made")])
    async with squad_of_two(tmp_path, sock_path, provider) as app:
        await store_groups(app.engine, "site", ["basic"])
        await app.dispatcher.handle(owner("web", "web:lead", "LEAD-NEW"))
        assert disk_settings("web:b") == {"tools": {"set": ["basic"]}}
        write_settings("web:b", "tools: {set: full}")
        await on_web(app, "/squad remove site b")
        pending = turn(app, "web:lead", "LEAD-BACK")
        card = await next_card(app, "web:lead")
        assert "group full" in open_card(app, "web:lead", card).question
        answer(app, "web:lead", f"yes {card}")
        await asyncio.wait_for(pending, 5)
        assert await state(app) == {"site": ("web:lead", ["web:a", "web:b"])}
        assert disk_settings("web:b") == {"tools": {"set": "full"}}


async def test_a_member_cannot_add_or_remove_squad_sessions(
    tmp_path: Path, sock_path: Path
) -> None:
    provider = FakeProvider([])
    provider.route(
        "MEMBER-GO",
        [
            tool_turn("squad", {"action": "add", "name": "site", "session": "x"}),
            tool_turn("squad", {"action": "remove", "name": "site", "session": "lead"}),
            text_turn("refused"),
        ],
    )
    async with squad_of_two(tmp_path, sock_path, provider) as app:
        await wake(app, "web:a", "MEMBER-GO")
        added, removed = await results(app, "web:a")
        assert "only the leader" in added and "only the leader" in removed
        assert await state(app) == {"site": ("web:lead", ["web:a"])}
        assert "web:x" not in await threads(app)


async def test_add_and_remove_need_a_session_and_change_nothing(
    tmp_path: Path, sock_path: Path
) -> None:
    provider = FakeProvider([])
    provider.route(
        "LEAD-BLANK",
        [
            tool_turn("squad", {"action": "add", "name": "site"}),
            tool_turn("squad", {"action": "remove", "name": "site"}),
            text_turn("done"),
        ],
    )
    async with squad_of_two(tmp_path, sock_path, provider) as app:
        await app.dispatcher.handle(owner("web", "web:lead", "LEAD-BLANK"))
        added, removed = await results(app, "web:lead")
        assert added == "error: add needs a session"
        assert removed == "error: remove needs a session"
        assert await state(app) == {"site": ("web:lead", ["web:a"])}


async def test_task_actions_and_arguments_point_to_the_task_tool(
    tmp_path: Path, sock_path: Path
) -> None:
    provider = FakeProvider([])
    provider.route(
        "LEAD-TASKS",
        [
            tool_turn("squad", {"action": "list", "name": "site"}),
            tool_turn("squad", {"action": "update", "name": "site", "id": 1}),
            tool_turn(
                "squad",
                {"action": "add", "name": "site", "session": "web:a", "assignees": []},
            ),
            text_turn("done"),
        ],
    )
    async with squad_of_two(tmp_path, sock_path, provider) as app:
        await app.dispatcher.handle(owner("web", "web:lead", "LEAD-TASKS"))
        listed, updated, assigned = await results(app, "web:lead")
        assert await state(app) == {"site": ("web:lead", ["web:a"])}
    assert listed.startswith("error: unknown action 'list'")
    assert updated.startswith("error: unknown action 'update'")
    assert "squad_task" in listed and "squad_task" in updated
    assert assigned == (
        "error: squad takes no assignees; for the task board, use the squad_task tool"
    )


def test_the_squad_schema_offers_no_task_arguments() -> None:
    assert "task_args" not in SQUAD_SPEC.parameters["properties"]


async def test_a_terminal_session_cannot_create_a_squad(
    tmp_path: Path, sock_path: Path
) -> None:
    provider = FakeProvider([])
    provider.route(
        "CLI-GO",
        [
            tool_turn("squad", {"action": "create", "name": "y", "lead_self": True}),
            text_turn("refused"),
        ],
    )
    async with running(tmp_path, sock_path, provider) as (app, _, _web):
        ticks = Ticks(app)
        await send_once(str(sock_path), "a", "CLI-GO", read_timeout=5)
        await ticks.wait("cli:a")  # send_once returns before the turn's tool result
        [terminal] = await results(app, "cli:a")
        assert terminal.startswith("error")
        assert await state(app) == {}


async def test_a_stranger_gets_no_turn_so_no_squad_tool(
    tmp_path: Path, sock_path: Path
) -> None:
    provider = FakeProvider([])
    provider.route(
        "STRANGER-GO",
        [
            tool_turn("squad", {"action": "create", "name": "x", "message": "hi"}),
            text_turn("refused"),
        ],
    )
    async with running(tmp_path, sock_path, provider) as (app, _, _web):
        await app.dispatcher.handle(
            Message(
                channel="imessage",
                sender=STRANGER,
                thread_key=STRANGER,
                text="STRANGER-GO",
            )
        )
        # A stranger's message is logged, never dispatched: no model call, no squad.
        assert provider.calls == []
        assert await results(app, STRANGER) == []
        assert await state(app) == {}


async def test_delete_asks_even_when_every_tool_is_approved(
    tmp_path: Path, sock_path: Path
) -> None:
    provider = FakeProvider([])
    provider.route(
        "DELETE-GO",
        [tool_turn("squad", {"action": "delete", "name": "site"}), text_turn("asked")],
    )
    async with squad_of_two(tmp_path, sock_path, provider, gate_approved=("*",)) as app:
        pending = turn(app, "web:lead", "DELETE-GO")
        card = await next_card(app, "web:lead")
        answer(app, "web:lead", f"no {card}")
        await pending
        assert await state(app) == {"site": ("web:lead", ["web:a"])}


@pytest.mark.parametrize(
    ("first", "second", "squad_left", "made_left"),
    [
        ("no", None, True, True),
        ("yes", "no", False, True),
        ("yes", "yes", False, False),
    ],
)
async def test_delete_takes_the_squad_then_only_approved_made_sessions(
    tmp_path: Path,
    sock_path: Path,
    first: str,
    second: str | None,
    squad_left: bool,
    made_left: bool,
) -> None:
    provider = FakeProvider([])
    provider.route(
        "DELETE-GO",
        [tool_turn("squad", {"action": "delete", "name": "site"}), text_turn("asked")],
    )
    async with squad_of_two(tmp_path, sock_path, provider) as app:
        await on_web(app, "/squad add site made")  # a session made for the squad
        pending = turn(app, "web:lead", "DELETE-GO")
        card = await next_card(app, "web:lead")
        answer(app, "web:lead", f"{first} {card}")
        if second is not None:
            card = await next_card(app, "web:lead", after=card)
            answer(app, "web:lead", f"{second} {card}")
        await pending
        expected = {"site": ("web:lead", ["web:a", "web:made"])} if squad_left else {}
        assert await state(app) == expected
        assert ("web:made" in await threads(app)) is made_left
        assert {"web:lead", "web:a"} <= await threads(app)


async def test_a_squads_delete_asks_about_and_takes_no_guarded_session(
    tmp_path: Path, sock_path: Path
) -> None:
    provider = FakeProvider([])
    provider.route(
        "DELETE-GO",
        [tool_turn("squad", {"action": "delete", "name": "site"}), text_turn("asked")],
    )
    async with squad_of_two(tmp_path, sock_path, provider) as app:
        for name in ("gone", "safe"):  # sessions made for the squad
            await on_web(app, f"/squad add site {name}")
        await on_web(app, "/session guard safe")
        pending = turn(app, "web:lead", "DELETE-GO")
        first = await next_card(app, "web:lead")
        answer(app, "web:lead", f"yes {first}")
        second = await next_card(app, "web:lead", after=first)
        asked = str(open_card(app, "web:lead", second).question)
        assert "web:gone" in asked and "web:safe" not in asked
        # The yes covers what the card named, whatever changed while it was open.
        await on_web(app, "/session unguard safe")
        answer(app, "web:lead", f"yes {second}")
        await pending
        assert {"web:gone", "web:safe"} & await threads(app) == {"web:safe"}
        [reply] = await results(app, "web:lead")
        assert "skipped 1 guarded: safe" in reply


async def test_the_leaders_own_made_session_is_never_deleted_by_its_own_delete(
    tmp_path: Path, sock_path: Path
) -> None:
    provider = FakeProvider([])
    provider.route(
        "MAKE-GO",
        [
            tool_turn(
                "squad",
                {"action": "create", "name": "site", "message": "DELETE-GO"},
            ),
            text_turn("made"),
        ],
    )
    provider.route(
        "DELETE-GO",
        [tool_turn("squad", {"action": "delete", "name": "site"}), text_turn("asked")],
    )
    async with running(tmp_path, sock_path, provider) as (app, _, _web):
        ticks = Ticks(app)
        await app.dispatcher.handle(owner("web", "web:main", "MAKE-GO"))
        # The made leader web:site-lead gets the message and deletes its squad. Its
        # card shows in the chat that asked for the squad, its proxy.
        card = await next_card(app, "web:main")
        answer(app, "web:main", f"yes {card}")
        await ticks.wait("web:site-lead")
        assert await state(app) == {}
        assert "web:site-lead" in await threads(app)
        [reply] = await results(app, "web:site-lead")
        assert "kept" in reply and "site-lead" in reply


@pytest.mark.parametrize(("verdict", "squad_kept"), [("no", True), ("yes", False)])
async def test_removing_the_last_member_asks_and_only_approval_deletes_the_squad(
    tmp_path: Path, sock_path: Path, verdict: str, squad_kept: bool
) -> None:
    provider = FakeProvider([])
    provider.route(
        "REMOVE-GO",
        [
            tool_turn("squad", {"action": "remove", "name": "site", "session": "a"}),
            text_turn("done"),
        ],
    )
    async with squad_of_two(tmp_path, sock_path, provider) as app:
        pending = turn(app, "web:lead", "REMOVE-GO")
        card = await next_card(app, "web:lead")
        answer(app, "web:lead", f"{verdict} {card}")
        await pending
        expected = {"site": ("web:lead", ["web:a"])} if squad_kept else {}
        assert await state(app) == expected
        assert "web:a" in await threads(app)


@pytest.mark.parametrize("action", ["remove", "delete"])
async def test_a_change_that_lands_just_after_the_owners_yes_is_not_overrun(
    tmp_path: Path, sock_path: Path, monkeypatch: pytest.MonkeyPatch, action: str
) -> None:
    provider = FakeProvider([])
    provider.route(
        "RISKY-GO",
        [
            tool_turn("squad", {"action": action, "name": "site", "session": "a"}),
            text_turn("tried"),
        ],
    )
    async with squad_of_two(tmp_path, sock_path, provider) as app:
        service = app.dispatcher._manager.squads
        assert isinstance(service, SquadService)
        real = getattr(service, action)

        async def beaten(*args: Any, **kwargs: Any) -> Any:
            """Another change wins the race for the lock."""
            await service.add("site", "b")
            return await real(*args, **kwargs)

        monkeypatch.setattr(service, action, beaten)
        pending = turn(app, "web:lead", "RISKY-GO")
        card = await next_card(app, "web:lead")
        answer(app, "web:lead", f"yes {card}")
        await pending
        assert await state(app) == {"site": ("web:lead", ["web:a", "web:b"])}
        [reply] = await results(app, "web:lead")
        assert "changed meanwhile" in reply


async def b_goes(app: App) -> None:
    assert await app.dispatcher._manager.delete("web:b")


async def b_leads(app: App) -> None:
    await on_web(app, "/squad leader site b", "web:other")


async def spend_reaches_its_limit(app: App) -> None:
    held = await on_web(app, "/squad limit site 0.5", "web:other")
    assert "so it is stopped" in held


@pytest.mark.parametrize(
    ("change", "left"),
    [
        (b_goes, ("web:lead", ["web:a"])),
        (b_leads, ("web:b", ["web:a", "web:lead"])),
        (spend_reaches_its_limit, ("web:lead", ["web:a", "web:b"])),
    ],
)
async def test_a_removal_with_no_card_is_refused_once_the_squad_has_changed(
    tmp_path: Path,
    sock_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    change: Callable[[App], Awaitable[None]],
    left: tuple[str, list[str]],
) -> None:
    provider = FakeProvider([text_turn("ok") for _ in range(3)])
    provider.route(
        "REMOVE-GO",
        [
            tool_turn("squad", {"action": "remove", "name": "site", "session": "a"}),
            text_turn("tried"),
        ],
    )
    spending = Completion(text="worked", tool_calls=(), usage=Usage(cost=0.6))
    provider.route("WORK-B", [[spending], text_turn("told")])
    async with squad_of_two(tmp_path, sock_path, provider) as app:
        await on_web(app, "/squad add site b")
        await wake(app, "web:b", "WORK-B")
        service = app.dispatcher._manager.squads
        assert isinstance(service, SquadService)
        real = service.remove

        async def beaten(*args: Any, **kwargs: Any) -> bool:
            """Another change wins the race for the lock."""
            await change(app)
            return await real(*args, **kwargs)

        monkeypatch.setattr(service, "remove", beaten)
        # A card would leave the turn waiting: the two members mean there is none.
        await asyncio.wait_for(turn(app, "web:lead", "REMOVE-GO"), 5)
        squads = await state(app)
        assert {name: (lead, sorted(m)) for name, (lead, m) in squads.items()} == {
            "site": left
        }
        [reply] = await results(app, "web:lead")
        assert reply == "error: squad site changed meanwhile; nothing was changed"


@pytest.mark.parametrize(("verdict", "joined"), [("yes", True), ("no", False)])
async def test_a_member_past_the_limit_asks_first(
    tmp_path: Path, sock_path: Path, verdict: str, joined: bool
) -> None:
    provider = FakeProvider([])
    provider.route(
        "LEAD-GO",
        [
            tool_turn(
                "squad",
                {"action": "add", "name": "site", "session": "b", "message": "B-GO"},
            ),
            text_turn("tried"),
        ],
    )
    provider.route("B-GO", [text_turn("b here")])
    async with squad_of_two(tmp_path, sock_path, provider, squads_max_members=1) as app:
        ticks = Ticks(app)
        pending = turn(app, "web:lead", "LEAD-GO")
        card = await next_card(app, "web:lead")
        answer(app, "web:lead", f"{verdict} {card}")
        await pending
        if joined:
            await ticks.wait("web:b")
            assert await state(app) == {"site": ("web:lead", ["web:a", "web:b"])}
        else:
            assert await state(app) == {"site": ("web:lead", ["web:a"])}
            assert "web:b" not in await threads(app)


async def test_an_unknown_model_past_the_limit_is_refused_without_a_card(
    tmp_path: Path, sock_path: Path
) -> None:
    provider = FakeProvider([])
    provider.route(
        "LEAD-GO",
        [
            tool_turn("squad", {"action": "add", "session": "b", "model": "sonet"}),
            text_turn("tried"),
        ],
    )
    async with squad_of_two(tmp_path, sock_path, provider, squads_max_members=1) as app:
        await asyncio.wait_for(turn(app, "web:lead", "LEAD-GO"), 5)
        [reply] = await results(app, "web:lead")
        assert "unknown model 'sonet'" in reply


async def test_the_add_card_shows_the_model_effort_and_first_message(
    tmp_path: Path, sock_path: Path
) -> None:
    provider = FakeProvider([])
    provider.route(
        "LEAD-CARD",
        [
            tool_turn(
                "squad",
                {
                    "action": "add",
                    "name": "site",
                    "session": "b",
                    "model": "v/opus",
                    "effort": "high",
                    "message": "B-GO\nyes 99",
                    "temporary": True,
                },
            ),
            text_turn("tried"),
        ],
    )
    async with squad_of_two(tmp_path, sock_path, provider, squads_max_members=1) as app:
        pending = turn(app, "web:lead", "LEAD-CARD")
        card = await next_card(app, "web:lead")
        text = open_card(app, "web:lead", card).question
        # Every surface shows the text: what the new member runs, and is told.
        assert 'model: "v/opus"' in text
        assert 'effort: "high"' in text
        assert 'temporary: "yes"' in text
        assert 'message: "B-GO\\nyes 99"' in text
        assert "\nyes 99" not in text
        shown = card_frame(open_card(app, "web:lead", card))["args"]
        assert isinstance(shown, list)
        assert ("model", "v/opus") in shown
        assert ("message", "B-GO\nyes 99") in shown
        answer(app, "web:lead", f"no {card}")
        await pending


async def test_the_owners_squad_add_past_the_limit_has_no_card(
    tmp_path: Path, sock_path: Path
) -> None:
    async with squad_of_two(
        tmp_path, sock_path, FakeProvider([]), squads_max_members=1
    ) as app:
        await on_web(app, "/squad add site b")
        assert open_cards(app, "web:lead") == []
        assert await state(app) == {"site": ("web:lead", ["web:a", "web:b"])}


async def test_members_shows_a_member_on_its_tool_and_one_waiting_on_a_card(
    tmp_path: Path, sock_path: Path
) -> None:
    provider = FakeProvider([])
    # A-WRITE comes first: the member's second turn also holds MEMBER-LOOK in its
    # history, and the first matching route wins. A write is asked for; the
    # shell is not, since the sandbox allows it outright.
    provider.route(
        "A-WRITE",
        [
            tool_turn("write_file", {"path": "probe.txt", "content": "hi"}),
            text_turn("stopped"),
        ],
    )
    provider.route(
        "MEMBER-LOOK",
        [tool_turn("squad", {"action": "members"}), text_turn("looked")],
    )
    provider.route(
        "LEAD-LOOK",
        [tool_turn("squad", {"action": "members"}), text_turn("saw it")],
    )
    async with squad_of_two(tmp_path, sock_path, provider) as app:
        await wake(app, "web:a", "MEMBER-LOOK")
        [own] = await results(app, "web:a")
        assert "working, running squad" in own

        pending = wake(app, "web:a", "A-WRITE")
        card = await next_card(app, "web:lead")  # shown to the leader
        await wake(app, "web:lead", "LEAD-LOOK")
        [report] = await results(app, "web:lead")
        lead, member = report.splitlines()[1:]
        assert f"waiting for approval #{card}" in member
        assert "waiting" not in lead
        answer(app, "web:lead", f"no {card}")
        await pending


async def test_members_shows_a_stopped_members_as_stopped_and_not_the_leader(
    tmp_path: Path, sock_path: Path
) -> None:
    # The leader's turn on the stop notice has no route; it takes this reply.
    provider = FakeProvider([text_turn("noted")])
    provider.route(
        "LEAD-LOOK",
        [tool_turn("squad", {"action": "members"}), text_turn("saw it")],
    )
    async with squad_of_two(tmp_path, sock_path, provider) as app:
        await on_web(app, "/squad stop site")
        await wake(app, "web:lead", "LEAD-LOOK")
        [report] = await results(app, "web:lead")
        lead, member = report.splitlines()[1:]
        assert ": stopped; last active " in member
        assert "stopped" not in lead


async def test_members_lists_each_members_open_tasks(
    tmp_path: Path, sock_path: Path
) -> None:
    provider = FakeProvider([])
    provider.route("ready for you", [text_turn("on it")])
    provider.route(
        "LEAD-LOOK",
        [tool_turn("squad", {"action": "members"}), text_turn("looked")],
    )
    async with squad_of_two(tmp_path, sock_path, provider) as app:
        await on_web(app, "/squad tasks site add draft --assign a")
        await wake(app, "web:lead", "LEAD-LOOK")
        [report] = await results(app, "web:lead")
        assert "; open tasks: #1 draft (todo)" in report


async def test_with_every_member_slot_busy_the_owners_chat_still_runs(
    tmp_path: Path, sock_path: Path
) -> None:
    provider = FakeProvider([])
    held = asyncio.Event()
    provider.route("A-HOLD", [text_turn("a done")], hold=held)
    provider.route("MAIN-HI", [text_turn("hi back")])
    async with squad_of_two(
        tmp_path, sock_path, provider, squads_max_concurrent=1
    ) as app:
        ticks = Ticks(app)
        member = wake(app, "web:a", "A-HOLD")
        await until(lambda: any("A-HOLD" in json.dumps(c) for c in provider.calls))
        await app.dispatcher.handle(owner("web", "web:main", "MAIN-HI"))
        await asyncio.wait_for(ticks.wait("web:main"), 5)
        held.set()
        await member


async def test_with_one_member_slot_a_second_members_turn_waits_for_the_first(
    tmp_path: Path, sock_path: Path
) -> None:
    provider = FakeProvider([])
    held = asyncio.Event()
    provider.route("A-HOLD", member_turns("a"), hold=held)
    provider.route("B-GO", [text_turn("b done")])
    async with squad_of_two(
        tmp_path, sock_path, provider, squads_max_concurrent=1
    ) as app:
        await on_web(app, "/squad add site b")
        first = wake(app, "web:a", "A-HOLD")
        await until(lambda: bool(runs_of(provider, "A-HOLD")))
        second = wake(app, "web:b", "B-GO")
        slots = app.dispatcher._manager._member_semaphore
        assert slots is not None
        await until(lambda: bool(slots._waiters))  # web:b is queued for the slot
        assert runs_of(provider, "B-GO") == []
        held.set()
        await asyncio.wait_for(asyncio.gather(first, second), 5)
        # Both of web:a's calls came first: it keeps the slot for its whole turn.
        order = ["B-GO" in json.dumps(call) for call in provider.calls]
        assert order == [False, False, True]


async def test_a_member_runs_three_subagents_at_a_time_and_others_keep_their_slots(
    tmp_path: Path, sock_path: Path
) -> None:
    agents = tmp_path / "agents"
    agents.mkdir()
    (agents / "researcher.md").write_text(AGENT_MD)
    provider = FakeProvider([])
    # Parent routes come first: a parent's calls also hold the task texts.
    provider.route(
        "MEMBER-SIX",
        [spawn(task) for task in TASKS[:6]] + [text_turn("six spawned")],
    )
    provider.route("MEMBER-ONE", [spawn(TASKS[6]), text_turn("one spawned")])
    provider.route("OWNER-ONE", [spawn(TASKS[7]), text_turn("owner spawned")])
    # Each subagent run parks on its own task text, so the test can count the
    # runs that have started, not merely that they were spawned.
    for task in TASKS:
        provider.route(task, [text_turn("never seen")], hold=asyncio.Event())

    def started() -> set[str]:
        """Tasks whose subagent has made its first model call."""
        return {
            task
            for task in TASKS
            if any(
                task in json.dumps(call) and SUB_PROMPT in json.dumps(call)
                for call in provider.calls
            )
        }

    async with squad_of_two(
        tmp_path, sock_path, provider, agents_dir=agents, squads_max_subagents=6
    ) as app:
        await wake(app, "web:a", "MEMBER-SIX")
        await until(lambda: len(started()) >= 3)
        await asyncio.sleep(0.05)
        assert len(started()) == 3  # the member's cap of three, not six

        await wake(app, "web:b", "MEMBER-ONE")
        await until(lambda: TASKS[6] in started())
        assert len(started()) == 4  # a second member still gets its slot

        await app.dispatcher.handle(owner("web", "web:main", "OWNER-ONE"))
        await until(lambda: TASKS[7] in started())

        # No subagent, the members' or the owner's, is offered the squad tool.
        for task in (TASKS[0], TASKS[6], TASKS[7]):
            specs = [
                {s.name for s in tools}
                for call, tools in zip(provider.calls, provider.tool_specs, strict=True)
                if SUB_PROMPT in json.dumps(call) and task in json.dumps(call)
            ]
            assert specs and all("squad" not in names for names in specs)


@pytest.mark.parametrize(
    ("sessions_answer", "keep_commands", "wake_kept", "command_kept"),
    [
        ("yes", False, False, False),
        ("no", False, True, True),
        ("yes", True, False, True),
        ("no", True, True, True),
    ],
)
async def test_a_squad_delete_card_names_the_schedules_its_sessions_end(
    tmp_path: Path,
    sock_path: Path,
    sessions_answer: str,
    keep_commands: bool,
    wake_kept: bool,
    command_kept: bool,
) -> None:
    provider = FakeProvider([])
    args: dict[str, object] = {"action": "delete", "name": "site"}
    if keep_commands:
        args["keep_commands"] = True
    provider.route("DELETE-GO", [tool_turn("squad", args), text_turn("asked")])
    async with squad_of_two(tmp_path, sock_path, provider) as app:
        await on_web(app, "/squad add site made")  # a session made for the squad
        cron = app.cron_service
        wake = await cron.create(
            description="digest",
            spec="@every 60",
            wake_channel="web",
            wake_thread="web:made",
            prompt="p",
        )
        run_row = await cron.create(
            description="backup",
            spec="@every 60",
            wake_channel="web",
            wake_thread="web:made",
            command="ls",
        )
        pending = turn(app, "web:lead", "DELETE-GO")
        first = await next_card(app, "web:lead")
        answer(app, "web:lead", f"yes {first}")
        second = await next_card(app, "web:lead", after=first)
        card = open_card(app, "web:lead", second)
        commands = "stay" if keep_commands else "end with it"
        assert "web:made's schedules end with it:" in str(card.question)
        assert f"web:made's scheduled commands {commands}:" in str(card.question)
        # The web card shows its note, not its question, so the schedules go there too.
        assert isinstance(card.shown_as, CallQuestion)
        note = str(card.shown_as.parts["note"])
        assert f"web:made's scheduled commands {commands}:" in note
        answer(app, "web:lead", f"{sessions_answer} {second}")
        await pending
        left = {row.id for row in await cron.list_enabled()}
        assert (wake in left) is wake_kept
        assert (run_row in left) is command_kept
        if not wake_kept:  # the result names what ended
            result = json.dumps(provider.calls[-1])
            assert f"#{wake} [@every 60] digest -> wakes web:made" in result


async def test_a_squad_delete_is_refused_when_its_card_misses_a_schedule(
    tmp_path: Path, sock_path: Path
) -> None:
    provider = FakeProvider([])
    delete = {"action": "delete", "name": "site"}
    provider.route("DELETE-GO", [tool_turn("squad", delete), text_turn("asked")])
    async with squad_of_two(tmp_path, sock_path, provider) as app:
        await on_web(app, "/squad add site made")  # a session made for the squad
        pending = turn(app, "web:lead", "DELETE-GO")
        first = await next_card(app, "web:lead")
        answer(app, "web:lead", f"yes {first}")
        second = await next_card(app, "web:lead", after=first)
        await app.cron_service.create(
            description="backup",
            spec="@every 60",
            wake_channel="web",
            wake_thread="web:made",
            command="ls",
        )
        answer(app, "web:lead", f"yes {second}")
        await pending

        assert SCHEDULES_CHANGED in json.dumps(provider.calls[-1])
        assert await app.store.channel("web:made") == "web"
        assert len(await app.cron_service.list_enabled()) == 1
        assert "site" in await on_web(app, "/squad list")
