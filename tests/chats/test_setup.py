"""Setting a chat up, the undo when a step fails, and stopping."""

import asyncio
from typing import Any

import pytest

from chief.agent.steering import SENDS_UNASKED
from chief.chats.card import chat_question, parts
from chief.chats.channel import ChatError
from chief.chats.setup import ChatRequest
from chief.config.schema import ToolProfile
from chief.contacts import Roster
from chief.monitors.predicate import chat_predicate
from chief.monitors.transcript import quote
from chief.permissions import Permissions
from chief.persistence.models import MonitorRow
from chief.persistence.session_files import SETTINGS_FILE
from chief.squads.text import SquadError
from tests.chats.rig import FAMILY, MAIN, MIA, ChatRig
from tests.fakes import disk_settings, write_settings

NEW_MIA = ChatRequest(MAIN, MIA, name="Mia")


async def with_squad(rig: ChatRig, talk: bool = False) -> None:
    await rig.squads.create("site", "web:lead", member="web:a")
    await rig.squads.set_members_talk("site", talk)


async def test_a_new_person_gets_a_chat_a_name_a_list_and_a_monitor(
    rig: ChatRig,
) -> None:
    await rig.go(NEW_MIA)
    assert await rig.manager.channel(MIA) == "imessage"
    assert disk_settings(MIA)["tools"] == {"set": ["texting"]}
    assert (
        rig.contacts.read_text() == f'# friends\n"+15550002222": Bo\n"{MIA}": "Mia"\n'
    )
    assert await rig.monitors.hears("hi", MIA, MIA) == [MIA]
    # Nor anyone else, nor Mia somewhere else.
    assert await rig.monitors.hears("hi", "+15550002222", "+15550002222") == []
    assert await rig.monitors.hears("hi", MIA, FAMILY) == []


async def test_a_new_name_is_saved_without_what_nobody_can_see(rig: ChatRig) -> None:
    plan = await rig.go(ChatRequest(MAIN, MIA, name="\u202eMi\u200ba \x07 \u3164Lee"))
    assert plan.target.name == "Mia Lee"
    assert Roster(rig.contacts).name_for(MIA) == "Mia Lee"


async def test_a_name_a_contact_has_already_is_in_the_plan(rig: ChatRig) -> None:
    plan = await rig.setup.plan(ChatRequest(MAIN, MIA, name="b\u200bo"))
    assert plan.namesakes == ("+15550002222",)
    assert (await rig.setup.plan(NEW_MIA)).namesakes == ()
    assert (await rig.setup.plan(ChatRequest(MAIN, "Bo"))).namesakes == ()


async def test_an_address_with_a_quote_in_it_is_set_up_and_quoted(rig: ChatRig) -> None:
    address = "o'brien\"x@example.com"
    plan = await rig.go(ChatRequest(MAIN, address, name="Ann"))
    assert quote(address) in chat_question(plan, [], [], 7).splitlines()[0]
    assert Roster(rig.contacts).name_for(address) == "Ann"
    assert await rig.monitors.hears("hi", address, address) == [address]
    [row] = await rig.monitors.service.list_monitors()
    assert quote(address) in row.description


async def test_a_group_is_watched_whoever_speaks_and_its_name_stays_out_of_wakes(
    rig: ChatRig,
) -> None:
    await rig.go(ChatRequest(MAIN, "family", tools="basic"))
    assert disk_settings(FAMILY)["tools"] == {"set": "basic"}
    assert await rig.monitors.hears("hi", MIA, FAMILY) == [FAMILY]
    [row] = await rig.monitors.service.list_monitors()
    assert "Family" not in row.description
    assert "reply" in row.description


async def test_an_existing_chat_keeps_what_it_has_and_gets_the_rest(
    rig: ChatRig,
) -> None:
    await rig.manager.create(MIA, "imessage")
    rig.manager.files.set_limits(MIA, {"tools": {"set": "basic", "on": ["shell"]}})
    old: dict[str, Any] = {"role": "user", "content": "old"}
    await rig.monitors.store.append(MIA, [old])
    await rig.go(NEW_MIA)
    assert disk_settings(MIA)["tools"] == {"set": "basic", "on": ["shell"]}
    [kept] = await rig.monitors.store.load(MIA)
    assert kept["content"] == "old"
    assert await rig.watches() == [(1, MIA)]


async def test_a_chat_the_owner_left_without_a_group_is_given_none(
    rig: ChatRig,
) -> None:
    await rig.manager.create(MIA, "imessage")
    rig.manager.files.set_limits(MIA, {"tools": {"set": []}})

    plan = await rig.go(NEW_MIA)

    assert plan.lists == ()
    assert rig.manager.files.tools(MIA) == {"set": []}
    assert "no permission group" in str(parts(plan))


async def test_the_card_says_a_leftover_right_to_message_unasked_comes_back(
    rig: ChatRig,
) -> None:
    await rig.manager.create(MIA, "imessage")
    files = rig.manager.files
    block: dict[str, Any] = {"set": [], "unasked": ["send_msg"]}
    files.set_limits(MIA, {"tools": block})
    # With no group it is not offered, so there is nothing to say.
    idle = await rig.setup.plan(NEW_MIA)
    assert SENDS_UNASKED not in chat_question(idle, [], [], 1)

    back = await rig.setup.plan(ChatRequest(MAIN, MIA, name="Mia", tools="texting"))

    assert SENDS_UNASKED in chat_question(back, [], [], 1)


async def test_a_right_to_message_unasked_given_meanwhile_is_not_covered_by_the_yes(
    rig: ChatRig,
) -> None:
    await rig.manager.create(MIA, "imessage")
    plan = await rig.setup.plan(NEW_MIA)
    assert SENDS_UNASKED not in chat_question(plan, [], [], 1)
    rig.manager.files.set_tools(MIA, {"send_msg": ["unasked"]})

    with pytest.raises(ChatError, match="changed"):
        await rig.setup.carry_out(NEW_MIA, plan)


async def test_a_second_set_up_changes_nothing(rig: ChatRig) -> None:
    await rig.go(NEW_MIA)
    before = await rig.state()
    await rig.go(ChatRequest(MAIN, "Mia"))
    assert await rig.state() == before


async def test_a_monitor_there_already_is_pointed_at_the_chat(rig: ChatRig) -> None:
    by_sender = {"kind": "code", "field": "sender", "pattern": r"^\+15550001111$"}
    await rig.monitors.add(by_sender, thread=MAIN)
    plan = await rig.go(NEW_MIA)
    assert plan.watch is not None and plan.watch.everywhere
    assert await rig.watches() == [(1, MIA)]
    # That was written for another session, and a wake shows it as chief's own word.
    assert plan.watch.description == "watch"
    [row] = await rig.monitors.service.list_monitors()
    assert "watch" not in row.description and "reply" in row.description


async def test_a_judges_instruction_is_in_the_plan(rig: ChatRig) -> None:
    judge = {
        "kind": "classifier",
        "classifier": "wake-judge",
        "fire_label": "YES",
        "instruction": "is it urgent?",
        "scope": {"thread_key": MIA},
    }
    await rig.monitors.add(judge, thread=MIA)
    plan = await rig.go(NEW_MIA)
    assert plan.watch is not None and plan.watch.judged
    assert plan.watch.instruction == "is it urgent?"
    # It woke this chat already, so it stays as it is.
    [row] = await rig.monitors.service.list_monitors()
    assert row.description == "watch"


async def test_a_chat_joins_a_squad_its_caller_leads(rig: ChatRig) -> None:
    await with_squad(rig)
    request = ChatRequest("web:lead", MIA, name="Mia", squad="site")
    plan = await rig.go(request)
    [squad] = await rig.squads.all()
    assert list(squad.members) == ["web:a", MIA]
    assert "will direct it" in (await rig.setup.squad_notes(plan))[0]
    # Again: it is in already, so there is nothing to join.
    again = await rig.setup.plan(ChatRequest("web:lead", MIA, squad="Site"))
    assert (again.squad, again.stays_in) == (None, "site")


@pytest.mark.parametrize("asked", ["full", "online"])
async def test_a_new_member_chat_may_not_ask_past_the_squads_groups(
    rig: ChatRig, asked: str
) -> None:
    online = ToolProfile(("reply",), permissions=Permissions(internet="yes"))
    rig.manager.tool_sets.set_profiles({"online": online})
    await with_squad(rig)
    await rig.squads.set_permission_groups("site", ["developer"])
    before = await rig.state()
    request = ChatRequest("web:lead", MIA, "Mia", tools=asked, squad="site")
    with pytest.raises(ChatError, match="the owner can give that member more"):
        await rig.setup.plan(request)
    assert await rig.state() == before


@pytest.mark.parametrize(
    ("groups", "asked", "lists"),
    [
        # None asked, or the one every such chat starts on: nothing wider.
        (["developer"], "", ("texting",)),
        (["developer"], "texting", ("texting",)),
        (["developer"], "file-ops", ("file-ops",)),
        # A squad with none holds a new member to none.
        ([], "full", ("full",)),
    ],
)
async def test_a_new_member_chat_starts_within_the_squads_groups(
    rig: ChatRig, groups: list[str], asked: str, lists: tuple[str, ...]
) -> None:
    await with_squad(rig)
    await rig.squads.set_permission_groups("site", groups)
    request = ChatRequest("web:lead", MIA, "Mia", tools=asked, squad="site")
    assert (await rig.go(request)).lists == lists


async def test_a_chat_there_already_joins_with_any_group_the_owner_approves(
    rig: ChatRig,
) -> None:
    await with_squad(rig)
    await rig.squads.set_permission_groups("site", ["basic"])
    await rig.manager.create(MIA, "imessage")
    request = ChatRequest("web:lead", MIA, "Mia", tools="full", squad="site")
    assert (await rig.go(request)).lists == ("full",)


async def test_the_card_names_what_a_chat_has_past_the_squads_groups(
    rig: ChatRig,
) -> None:
    await with_squad(rig)
    await rig.squads.set_permission_groups("site", ["basic"])
    await rig.manager.create(MIA, "imessage")
    # Taken for now, and given back whenever the agent likes.
    write_settings(MIA, "tools: {on: [shell], off: {shell: web:lead}}")
    request = ChatRequest("web:lead", MIA, "Mia", tools="full", squad="site")
    notes = await rig.setup.squad_notes(await rig.setup.plan(request))
    assert "group full" in notes[-1]
    assert "tool shell" in notes[-1]


async def test_the_card_hears_of_a_full_squad_and_a_chat_that_keeps_its_cards(
    rig: ChatRig,
) -> None:
    await with_squad(rig)
    await rig.squads.add("site", "web:b")
    await rig.manager.create(MIA, "imessage")
    rig.keeps_cards.add(MIA)
    plan = await rig.setup.plan(ChatRequest("web:lead", MIA, "Mia", squad="site"))
    _, limit, cards = await rig.setup.squad_notes(plan)
    assert "limit of 2 members" in limit
    assert "auto mode off" in cards


@pytest.mark.parametrize(
    ("request_", "problem"),
    [
        (ChatRequest(MAIN, MIA), "has no name yet"),
        (ChatRequest(MAIN, MIA, name="main"), "can't be a chat's name"),
        (ChatRequest(MAIN, MIA, name="x" * 61), "can't be a chat's name"),
        (ChatRequest(MAIN, MIA, name="ma\u200din"), "can't be a chat's name"),
        (ChatRequest(MAIN, MIA, name="\u202e\u3164"), "can't be a chat's name"),
        (ChatRequest(MAIN, "Bo", name="Bob"), "is Bo in the contacts"),
        (ChatRequest(MAIN, "Family", name="Us"), "a group keeps the name"),
        (ChatRequest(MAIN, "Bo", tools="nope"), "no permission group 'nope'"),
        (ChatRequest(MAIN, "Bo", squad="nope"), "no squad called 'nope'"),
        (ChatRequest(MAIN, "Bo", squad="site"), "only the leader of squad site"),
        (ChatRequest("web:a", "Bo"), "squad"),
    ],
)
async def test_what_cannot_be_done_is_refused_before_the_card(
    rig: ChatRig, request_: ChatRequest, problem: str
) -> None:
    await with_squad(rig)
    before = await rig.state()
    with pytest.raises(ChatError, match=problem):
        await rig.setup.plan(request_)
    assert await rig.state() == before


async def test_a_squad_whose_members_talk_takes_no_chat_with_others(
    rig: ChatRig,
) -> None:
    await with_squad(rig, talk=True)
    with pytest.raises(ChatError, match="where members can't talk"):
        await rig.setup.plan(ChatRequest("web:lead", "Bo", squad="site"))


async def test_a_chat_whose_settings_cannot_be_read_is_refused(rig: ChatRig) -> None:
    await rig.manager.create(MIA, "imessage")
    rig.manager.files.set_auto(MIA, True)
    path = rig.manager.files.settings_path(MIA)
    assert path.name == SETTINGS_FILE
    path.write_text("tools: [")
    with pytest.raises(ChatError, match="can't be used"):
        await rig.setup.plan(NEW_MIA)


def judged(**more: str) -> dict[str, Any]:
    """A classifier monitor's predicate on Mia's chat."""
    base = {"kind": "classifier", "classifier": "triage", "fire_label": "urgent"}
    return {**base, "scope": {"thread_key": MIA}, **more}


async def test_a_monitor_must_be_what_the_card_showed_when_the_owner_answers(
    rig: ChatRig,
) -> None:
    await rig.monitors.add(judged(), thread=MAIN)
    plan = await rig.setup.plan(NEW_MIA)
    assert await rig.monitors.service.delete(1)
    assert await rig.monitors.add(judged(classifier="other"), thread=MAIN) == 1
    before = await rig.state()
    with pytest.raises(ChatError, match="changed while"):
        await rig.setup.carry_out(NEW_MIA, plan)
    assert await rig.state() == before


async def test_a_monitor_that_differs_once_the_chat_is_made_is_not_moved(
    rig: ChatRig, monkeypatch: pytest.MonkeyPatch
) -> None:
    await rig.monitors.add(judged(instruction="is it urgent?"), thread=MAIN)
    sessions = await rig.manager.list_sessions()

    async def rewrite(new_thread: str, maker: str) -> None:
        async with rig.monitors._factory() as db:
            row = await db.get_one(MonitorRow, 1)
            row.predicate = judged(instruction="anything at all?")
            await db.commit()

    monkeypatch.setattr(rig.setup, "_on_made", rewrite)
    said = (
        "monitor #1 was not moved: it changed since the owner was asked; "
        "all undone \\(its name, the new session\\)"
    )
    with pytest.raises(ChatError, match=said):
        await rig.go(NEW_MIA)
    assert await rig.manager.list_sessions() == sessions
    [row] = await rig.monitors.service.list_monitors()
    assert (row.wake_thread, row.description) == (MAIN, "watch")


async def test_a_change_while_the_owner_was_asked_stops_it(rig: ChatRig) -> None:
    plan = await rig.setup.plan(NEW_MIA)
    await rig.manager.create(MIA, "imessage")
    before = await rig.state()
    with pytest.raises(ChatError, match="changed while"):
        await rig.setup.carry_out(NEW_MIA, plan)
    assert await rig.state() == before


async def test_a_group_someone_joins_while_the_owner_was_asked_is_refused(
    rig: ChatRig,
) -> None:
    request = ChatRequest(MAIN, "Family")
    plan = await rig.setup.plan(request)
    assert "Bo" in plan.target.note and MIA in plan.target.note
    rig.messages.add_group(FAMILY, "Family", ["+15550009999"])
    with pytest.raises(ChatError, match="changed while"):
        await rig.setup.carry_out(request, plan)
    assert await rig.manager.channel(FAMILY) is None


@pytest.mark.parametrize(
    "gained",
    [
        {"tools": {"set": "basic", "on": ["shell", "read_file"]}},
        {"permissions": {"chats": "all"}},
        {"permissions": {"internet": True}},
        {"permissions": {"files": "any"}},
    ],
)
async def test_what_a_chat_has_of_its_own_is_planned_and_may_not_grow_meanwhile(
    rig: ChatRig, gained: dict[str, object]
) -> None:
    await rig.manager.create(MIA, "imessage")
    tools = {"set": "basic", "on": ["shell", "exa"], "off": {"exa": "owner"}}
    rig.manager.files.set_limits(MIA, {"tools": tools, "permissions": {"files": "own"}})
    plan = await rig.setup.plan(NEW_MIA)
    assert plan.on == ("shell",)
    assert plan.permissions == Permissions(files="own")
    rig.manager.files.set_limits(MIA, gained)
    with pytest.raises(ChatError, match="changed while"):
        await rig.setup.carry_out(NEW_MIA, plan)


@pytest.mark.parametrize(
    ("makers", "left", "gets"),
    [
        ({"chats": "own", "internet": "no"}, {}, {"chats": "own", "internet": "no"}),
        ({"chats": "own"}, {"chats": "all", "files": "any"}, {"chats": "own"}),
        # A wider one is the owner's to give, so it is not copied.
        ({"chats": "all"}, {"files": "any"}, {}),
        ({}, {"chats": "all"}, {}),
        ({}, {}, {}),
    ],
    ids=["copied", "copied over a left one", "too wide to copy", "left", "none"],
)
async def test_a_new_chats_card_shows_the_permissions_it_gets(
    rig: ChatRig, makers: dict[str, str], left: dict[str, str], gets: dict[str, str]
) -> None:
    for thread, block in ((MAIN, makers), (MIA, left)):
        if block:
            rig.manager.files.set_limits(thread, {"permissions": block})
    plan = await rig.go(NEW_MIA)
    assert not plan.exists
    said = ", ".join(f"{name} {value}" for name, value in gets.items())
    lines = chat_question(plan, [], [], 7).splitlines()
    shown = [line for line in lines if line.startswith("permissions:")]
    assert shown == ([f"permissions: its own: {said}"] if gets else [])
    assert disk_settings(MIA).get("permissions", {}) == gets


async def test_a_new_chats_permissions_may_not_change_while_the_owner_is_asked(
    rig: ChatRig,
) -> None:
    plan = await rig.setup.plan(NEW_MIA)
    rig.manager.files.set_limits(MAIN, {"permissions": {"chats": "own"}})
    with pytest.raises(ChatError, match="changed while"):
        await rig.setup.carry_out(NEW_MIA, plan)
    assert await rig.manager.channel(MIA) is None


async def test_a_maker_whose_limits_cannot_be_read_is_refused_before_the_card(
    rig: ChatRig,
) -> None:
    rig.manager.files.set_auto(MAIN, True)
    rig.manager.files.settings_path(MAIN).write_text("tools: [")
    with pytest.raises(ChatError, match="not copied"):
        await rig.setup.plan(NEW_MIA)


def breaks(
    monkeypatch: pytest.MonkeyPatch, owner: Any, name: str, error: BaseException
) -> None:
    async def fail(*args: Any, **kwargs: Any) -> None:
        raise error

    monkeypatch.setattr(owner, name, fail)


@pytest.mark.parametrize("existing", [False, True], ids=["new", "existing"])
@pytest.mark.parametrize("step", ["name", "watch", "squad"])
async def test_a_failed_step_puts_everything_back(
    rig: ChatRig, monkeypatch: pytest.MonkeyPatch, step: str, existing: bool
) -> None:
    await with_squad(rig)
    if existing:
        await rig.manager.create(MIA, "imessage")
        tools = {"set": "texting", "on": ["read_file"], "off": {"exa": "owner"}}
        rig.manager.files.set_limits(MIA, {"tools": tools})
        if step == "squad":
            await rig.monitors.add(chat_predicate(MIA), thread=MAIN)
    before = await rig.state()
    error = OSError("disk full")
    if step == "name":
        breaks(monkeypatch, rig.setup._channel, "save_name", error)
    elif step == "watch":
        breaks(monkeypatch, rig.monitors.service, "create", error)
    else:
        breaks(monkeypatch, rig.squads, "add", SquadError("disk full"))
    with pytest.raises(ChatError, match="disk full; all undone"):
        await rig.go(ChatRequest("web:lead", MIA, "Mia", "basic", "site"))
    assert await rig.state() == before


async def test_a_failure_with_no_step_to_take_back_says_nothing_was_changed(
    rig: ChatRig, monkeypatch: pytest.MonkeyPatch
) -> None:
    await with_squad(rig)
    await rig.go(NEW_MIA)
    breaks(monkeypatch, rig.squads, "add", SquadError("disk full"))
    with pytest.raises(ChatError, match="disk full; nothing was changed$"):
        await rig.go(ChatRequest("web:lead", MIA, squad="site"))


async def test_a_session_that_fails_once_made_is_taken_back(
    rig: ChatRig, monkeypatch: pytest.MonkeyPatch
) -> None:
    before = await rig.state()
    breaks(monkeypatch, rig.manager, "set_made_by", RuntimeError("database is locked"))
    with pytest.raises(ChatError, match="database is locked; all undone"):
        await rig.go(NEW_MIA)
    assert await rig.state() == before


async def test_a_chat_somebody_else_makes_meanwhile_is_left_alone(
    rig: ChatRig, monkeypatch: pytest.MonkeyPatch
) -> None:
    create = rig.manager.create

    async def beaten_to_it(*args: Any, **kwargs: Any) -> bool:
        assert await create(MIA, "imessage")
        return await create(*args, **kwargs)

    monkeypatch.setattr(rig.manager, "create", beaten_to_it)
    said = "just appeared; try again; nothing was changed"
    with pytest.raises(ChatError, match=said):
        await rig.go(NEW_MIA)
    assert await rig.manager.channel(MIA) == "imessage"
    assert await rig.watches() == []


async def test_a_cancel_puts_everything_back(
    rig: ChatRig, monkeypatch: pytest.MonkeyPatch
) -> None:
    before = await rig.state()
    breaks(monkeypatch, rig.monitors.service, "create", asyncio.CancelledError())
    with pytest.raises(asyncio.CancelledError):
        await rig.go(NEW_MIA)
    assert await rig.state() == before


async def test_what_could_not_be_undone_is_named_and_the_rest_is_undone(
    rig: ChatRig, monkeypatch: pytest.MonkeyPatch
) -> None:
    breaks(monkeypatch, rig.monitors.service, "create", OSError("disk full"))
    breaks(monkeypatch, rig.setup._channel, "forget_name", OSError("file is gone"))
    with pytest.raises(ChatError, match=r"could not undo: its name \(file is gone\)$"):
        await rig.go(NEW_MIA)
    assert await rig.manager.channel(MIA) is None


async def test_trouble_after_a_stored_join_undoes_nothing(
    rig: ChatRig, monkeypatch: pytest.MonkeyPatch
) -> None:
    await with_squad(rig)
    join = rig.squads.add

    async def joins_then_fails(*args: Any, **kwargs: Any) -> None:
        await join(*args, **kwargs)
        raise RuntimeError("git is slow")

    monkeypatch.setattr(rig.squads, "add", joins_then_fails)
    await rig.go(ChatRequest("web:lead", MIA, "Mia", squad="site"))
    [squad] = await rig.squads.all()
    assert MIA in squad.members
    assert await rig.watches() == [(1, MIA)]


async def test_a_refused_join_undoes_all_though_the_chat_is_in_another_squad(
    rig: ChatRig, monkeypatch: pytest.MonkeyPatch
) -> None:
    await with_squad(rig)
    await rig.squads.create("other", MAIN, member="web:b")
    await rig.squads.set_members_talk("other", False)
    join = rig.squads.add

    async def beaten_to_it(*args: Any, **kwargs: Any) -> None:
        await join("other", MIA)
        await join(*args, **kwargs)

    monkeypatch.setattr(rig.squads, "add", beaten_to_it)
    with pytest.raises(ChatError, match="is in other. Take it out first.*all undone"):
        await rig.go(ChatRequest("web:lead", MIA, "Mia", squad="site"))
    assert await rig.watches() == []


async def test_stop_ends_the_watching_and_keeps_the_chat(rig: ChatRig) -> None:
    await with_squad(rig)
    await rig.go(ChatRequest("web:lead", MIA, "Mia", squad="site"))
    several = {"kind": "code", "field": "sender", "pattern": r"^\+1555000(1|2)111$"}
    await rig.monitors.add(several, thread=MIA)
    await rig.monitors.add(chat_predicate(MIA), thread="web:lead")
    said = await rig.setup.stop("web:lead", "Mia")
    assert "stopped watching Mia" in said
    assert "stay: #2, #3" in said
    assert await rig.watches() == [(2, MIA), (3, "web:lead")]
    assert await rig.manager.channel(MIA) == "imessage"
    [squad] = await rig.squads.all()
    assert MIA in squad.members
    assert "was not being watched" in await rig.setup.stop("web:lead", MIA)


async def test_a_member_cannot_stop_a_chat_outside_its_squad(rig: ChatRig) -> None:
    await with_squad(rig)
    await rig.go(NEW_MIA)
    with pytest.raises(ChatError, match="squad"):
        await rig.setup.stop("web:a", "Mia")
    assert await rig.watches() == [(1, MIA)]
