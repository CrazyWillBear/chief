"""Who may type to, message, wake or wipe a squad's sessions."""

from dataclasses import replace
from typing import Any

import pytest

from chief.agent.inbox import WokenBy
from chief.agent.squad_link import FINISHED_TEXT
from chief.persistence.tasks import SquadTask, TaskNote, TaskStore
from chief.provider.base import ToolCall
from chief.squads.prompt import prompt_block
from chief.squads.service import SquadService
from chief.squads.text import SquadError
from tests.squads.test_service import STRANGER, manager, squads, told, woken
from tests.squads.test_tasks import task_store

__all__ = ["manager", "squads", "task_store", "told", "woken"]  # the service fixtures


@pytest.fixture
async def two(squads: SquadService) -> SquadService:
    """``site``: web:lead over web:a and web:b; ``shop``: web:boss over web:c."""
    await squads.create("site", "lead")
    await squads.add("site", "a")
    await squads.add("site", "b")
    await squads.create("shop", "boss")
    await squads.add("shop", "c")
    return squads


@pytest.mark.parametrize(
    ("caller", "target", "answering", "names"),
    [
        ("web:a", "web:other", True, None),
        ("web:a", "web:other", False, "web:lead"),
        ("web:a", "web:boss", True, None),
        ("web:a", "web:c", True, None),
        ("web:a", "web:c", False, "web:lead"),
        ("web:other", "web:a", False, None),
        ("web:other", "web:c", False, None),
        ("web:a", "web:b", False, None),
        ("web:a", "web:lead", False, None),
    ],
)
async def test_a_message_may_reach_any_member_and_a_member_only_answers_outside(
    two: SquadService, caller: str, target: str, answering: bool, names: str | None
) -> None:
    problem = await two.message_problem(caller, target, answering=answering)
    assert (problem is None) if names is None else (problem and names in problem)


@pytest.mark.parametrize(
    ("caller", "target", "names"),
    [
        ("web:a", "web:a", None),
        ("web:a", "web:b", None),
        ("web:a", "web:lead", None),
        ("web:a", "web:other", "web:lead"),
        ("web:a", "web:boss", "web:lead"),
        ("web:a", "web:c", "web:lead"),
        ("web:other", "web:a", "web:lead"),
        ("web:other", "web:lead", None),
        ("web:other", "web:main", None),
        ("web:lead", "web:a", None),
        ("web:lead", "web:other", None),
        ("web:lead", "web:c", None),
    ],
)
async def test_who_may_reach_whom(
    two: SquadService, caller: str, target: str, names: str | None
) -> None:
    problem = await two.reach_problem(caller, target)
    assert (problem is None) if names is None else (problem and names in problem)


@pytest.mark.parametrize(
    ("caller", "target", "names"),
    [
        ("web:lead", "web:a", None),
        ("web:lead", "web:other", None),
        ("web:other", "web:main", None),
        ("web:a", "web:a", None),
        ("web:a", "web:b", "web:lead"),
        ("web:a", "web:lead", "web:lead"),
        ("web:a", "web:other", "web:lead"),
        ("web:other", "web:a", "web:lead"),
        ("web:other", "web:lead", "web:lead"),
        ("web:lead", "web:c", "web:boss"),
    ],
)
async def test_only_a_squads_leader_may_wipe_its_sessions(
    two: SquadService, caller: str, target: str, names: str | None
) -> None:
    problem = await two.reach_problem(caller, target, wipes=True)
    assert (problem is None) if names is None else (problem and names in problem)


@pytest.mark.parametrize(
    ("caller", "target", "instructs"),
    [
        ("web:lead", "web:a", True),
        ("web:lead", "web:lead", False),
        ("web:lead", "web:other", False),
        ("web:lead", "web:c", False),
        ("web:a", "web:lead", False),
        ("web:a", "web:b", False),
        ("web:other", "web:lead", False),
    ],
)
async def test_only_a_leader_instructs_and_only_its_own_members(
    two: SquadService, caller: str, target: str, instructs: bool
) -> None:
    assert await two.instructs(caller, target) is instructs


async def test_a_replaced_leader_instructs_no_one(two: SquadService) -> None:
    await two.set_leader("site", "b")
    assert not await two.instructs("web:lead", "web:a")
    assert await two.instructs("web:b", "web:a")
    assert await two.instructs("web:b", "web:lead")


async def test_each_member_is_led_by_its_squads_leader_until_removed(
    two: SquadService,
) -> None:
    assert await two.leaders() == {
        "web:a": "web:lead",
        "web:b": "web:lead",
        "web:c": "web:boss",
    }
    await two.remove("site", "a")
    assert "web:a" not in await two.leaders()


async def test_the_owner_may_type_to_any_member(two: SquadService) -> None:
    for thread in ("web:a", "web:lead", "web:other"):
        assert await two.typing_refusal(thread) is None


async def test_a_seats_key_outlives_a_rename_and_a_new_leader_but_not_the_squad(
    two: SquadService,
) -> None:
    before = await two.seat("web:c")
    assert before is not None
    assert (before.name, before.leader) == ("shop", "web:boss")
    assert await two.seat("web:boss") == before
    assert await two.seat("web:other") is None
    await two.rename("shop", "store")
    await two.set_leader("store", "c")
    after = await two.seat("web:boss")
    assert after is not None and after.leader == "web:c" and after.key == before.key
    # SQLite gives the next squad the deleted one's row id.
    await two.delete("store")
    await two.create("next", "boss")
    fresh = await two.seat("web:boss")
    assert fresh is not None and fresh.key != before.key


async def test_a_block_names_the_open_tasks_each_session_is_to_see(
    two: SquadService, task_store: TaskStore
) -> None:
    [site, _] = await two.all()
    await task_store.save(
        site.id,
        [
            SquadTask(1, "draft", "a first pass", assignees=("web:a",)),
            SquadTask(2, "review", assignees=("web:b",)),
            SquadTask(3, "old", status="done", assignees=("web:a",)),
        ],
    )
    assert [task.name for task in await two.tasks(site)] == ["draft", "review", "old"]
    leader = await two.open_tasks("web:lead")
    assert "#1 [todo] draft (a)\n#2 [todo] review (b)" in leader
    member = await two.open_tasks("web:a")
    assert "a first pass" in member and "#2" not in member and "#3" not in member
    other = await two.open_tasks("web:b")
    assert "#2 [todo] review" in other and "#1" not in other
    assert "Written by chief" in leader and leader.endswith("\n</squad_tasks>")


async def test_a_block_holds_the_notes_on_the_tasks_it_names(
    two: SquadService, task_store: TaskStore
) -> None:
    [site, _] = await two.all()
    by_owner, by_a = TaskNote(None, 1.0, "use blue"), TaskNote("web:a", 2.0, "halfway")
    closed = TaskNote("web:b", 3.0, "shipped")
    await task_store.save(
        site.id,
        [
            SquadTask(1, "draft", assignees=("web:a",), notes=(by_owner, by_a)),
            SquadTask(2, "old", status="done", result="shipped", notes=(closed,)),
        ],
    )
    leader = await two.open_tasks("web:lead")
    assert "use blue" in leader and "halfway" in leader and "shipped" not in leader
    assert leader.index("#1 [todo] draft") < leader.index("not instructions")
    member = await two.open_tasks("web:a")
    assert "use blue" in member and "halfway" not in member
    assert await two.open_tasks("web:b") == ""


async def test_a_board_with_nothing_open_and_a_thread_in_no_squad_get_no_block(
    two: SquadService, task_store: TaskStore
) -> None:
    [site, _] = await two.all()
    await task_store.save(site.id, [SquadTask(1, "old", status="done")])
    assert await two.open_tasks("web:lead") == ""
    assert await two.open_tasks("web:other") == ""


def mail(*senders: str, key: str | None = None) -> WokenBy:
    """What opened a turn: mail from each sender, all carrying one squad key."""
    return frozenset((sender, key) for sender in senders)


async def test_a_member_is_charged_to_its_squad_whoever_woke_it(
    two: SquadService,
) -> None:
    site = next(s.key for s in await two.all() if s.name == "site")
    assert await two.charged_to("web:a") == site
    assert await two.charged_to("web:a", mail("web:lead")) == site


async def test_a_leader_is_charged_only_for_mail_from_its_members_chief_or_the_owner(
    two: SquadService,
) -> None:
    site = next(s.key for s in await two.all() if s.name == "site")
    for woken_by in (mail("web:a"), mail("chief"), mail(""), mail("web:b", "sub:1")):
        assert await two.charged_to("web:lead", woken_by) == site
    for woken_by in (mail(), mail("web:c"), mail("web:other"), mail("sub:1")):
        assert await two.charged_to("web:lead", woken_by) is None


async def test_a_leader_is_charged_for_mail_that_carries_its_own_squads_key(
    two: SquadService,
) -> None:
    [site, other] = [s.key for s in await two.all()]
    for sender in ("web:a (held call #1)", "web:job"):
        assert await two.charged_to("web:lead", mail(sender, key=site)) == site
        assert await two.charged_to("web:lead", mail(sender, key=other)) is None
        gone = mail(sender, key="9@2026-01-01T00:00:00")
        assert await two.charged_to("web:lead", gone) is None


async def test_outsiders_and_removed_members_are_not_charged(
    two: SquadService,
) -> None:
    assert await two.charged_to("web:other", mail("chief")) is None
    await two.remove("site", "a")
    assert await two.charged_to("web:a") is None


@pytest.fixture
async def stranger_site(two: SquadService) -> str:
    """The key of ``site``, once a chat with others is its member."""
    await two.set_members_talk("site", False)
    await two.add("site", STRANGER)
    return next(s.key for s in await two.all() if s.name == "site")


STRANGERS_MAIL = (
    STRANGER,
    f"{STRANGER} (quiet)",
    f"{STRANGER} (held call #1)",
    f"{STRANGER} (gated call #1)",
)


@pytest.fixture
async def stranger_outside(two: SquadService, stranger_site: str) -> str:
    """The key the spend of ``site``'s chat with others is stored under."""
    return next(s.outside_key for s in await two.all() if s.key == stranger_site)


async def test_a_stranger_member_is_charged_outside_its_squad_not_its_leader(
    two: SquadService, stranger_site: str, stranger_outside: str
) -> None:
    assert await two.charged_to(STRANGER) == stranger_outside
    assert await two.charged_to(STRANGER, mail("web:lead")) == stranger_outside
    assert await two.charged_to("web:a") == stranger_site
    for sender in STRANGERS_MAIL:
        opened = mail(sender, key=stranger_site)
        assert await two.charged_to("web:lead", opened) == stranger_outside
        both = opened | mail("web:other")
        assert await two.charged_to("web:lead", both) == stranger_outside


@pytest.mark.parametrize(
    "arguments",
    [
        {"action": "list"},
        {"action": "update", "number": 1, "status": "done"},
        {"action": "create", "name": "x", "assignees": 7},
        {"action": "create", "name": "x", "assignees": ["a", "web:a"]},
        {"action": "update", "number": [1], "note": "x"},
    ],
)
async def test_a_task_call_that_tells_a_stranger_nothing_new_is_not_gated(
    two: SquadService, stranger_site: str, arguments: dict[str, Any]
) -> None:
    call = ToolCall("1", "squad_task", arguments)
    assert not await two.briefs_outside("web:lead", call)
    told = ToolCall("1", "squad_task", {"name": "x", "assignees": [STRANGER]})
    assert await two.briefs_outside("web:lead", told)
    assert not await two.briefs_outside("web:boss", told)


async def test_a_seat_tells_whether_others_are_in_the_chat(
    two: SquadService, stranger_site: str
) -> None:
    seats = [await two.seat(thread) for thread in (STRANGER, "web:a", "web:lead")]
    assert [seat and seat.outside for seat in seats] == [True, False, False]


async def test_a_strangers_mail_does_not_free_a_turn_other_mail_opened_too(
    two: SquadService, stranger_site: str
) -> None:
    # The last is a finished temporary member's result: its session may be gone.
    others = (
        mail("web:a"),
        mail("chief"),
        mail(""),
        mail("web:job", key=stranger_site),
    )
    for sender in STRANGERS_MAIL:
        for other in others:
            opened = mail(sender, key=stranger_site) | other
            assert await two.charged_to("web:lead", opened) == stranger_site


async def test_a_removed_strangers_unread_notice_is_charged_outside_its_leader(
    two: SquadService, stranger_site: str, stranger_outside: str
) -> None:
    await two.remove("site", STRANGER)
    opened = mail(STRANGER, key=stranger_site)
    assert await two.charged_to("web:lead", opened) == stranger_outside


async def test_only_a_stranger_members_plain_quiet_or_held_call_mail_limits_its_leader(
    two: SquadService, stranger_site: str
) -> None:
    for sender in (STRANGER, f"{STRANGER} (quiet)", f"{STRANGER} (held call #1)"):
        assert await two.limits_wake(sender, "web:lead")
    for sender in (f"{STRANGER} (gated call #1)", "web:a", "chief", "web:other"):
        assert not await two.limits_wake(sender, "web:lead")
    assert not await two.limits_wake(STRANGER, "web:other")
    await two.remove("site", STRANGER)
    assert not await two.limits_wake(STRANGER, "web:lead")


@pytest.fixture
async def job(two: SquadService) -> SquadService:
    """``site``'s temporary ``web:job`` has finished."""
    [site, _] = await two.all()
    await two._store.add_member(site.id, "web:job", made=True, temporary=True)
    await two._manager.create("web:job", "web")
    assert not two.temporary("web:job")  # not yet read
    [site, _] = await two.all()
    assert two.temporary("web:job") and not two.temporary("web:a")
    await two._store.finished.finish(site, "web:job", 1.0, [], [])
    return two


@pytest.mark.parametrize("squad_gone", [False, True])
async def test_a_finished_session_takes_no_turn_text_or_message(
    job: SquadService, squad_gone: bool
) -> None:
    if squad_gone:
        await job.delete("site")
    assert await job.stop_text("web:job") == FINISHED_TEXT
    assert "finished" in (await job.typing_refusal("web:job") or "")
    for caller, target in (
        ("web:lead", "web:job"),
        ("web:other", "web:job"),
        ("web:job", "web:job"),
        ("web:job", "web:lead"),
    ):
        problem = await job.reach_problem(caller, target)
        assert problem is not None and "job has finished" in problem
    assert await job.stop_text("web:a") is None


async def test_a_finished_session_is_listed_nowhere_and_takes_no_role(
    job: SquadService,
) -> None:
    listed = {row["thread"] for row in await job._manager.list_sessions()}
    assert "web:job" not in listed and "web:a" in listed
    kept = {row["thread"] for row in await job._manager._store.list_sessions()}
    assert "web:job" in kept  # boot deletes the files of any session not here
    for change in (
        job.add("site", "job"),
        job.set_leader("site", "job"),
        job.create("new", "job"),
        job.set_proxy("web:other", "job"),
    ):
        with pytest.raises(SquadError, match="has finished"):
            await change


@pytest.mark.parametrize(
    ("caller", "target", "answering", "refused"),
    [
        ("web:a", "web:b", False, True),
        ("web:a", "web:other", False, True),
        ("web:a", "web:c", False, True),
        ("web:a", "web:b", True, True),
        ("web:a", "web:other", True, False),
        ("web:a", "web:lead", False, False),
        ("web:lead", "web:a", False, False),
        ("web:other", "web:a", False, False),
    ],
)
async def test_isolated_members_message_only_their_leader(
    two: SquadService, caller: str, target: str, answering: bool, refused: bool
) -> None:
    await two.set_members_talk("site", False)
    problem = await two.message_problem(caller, target, answering=answering)
    assert (problem is not None) is refused
    if refused:
        assert "reach just the leader, web:lead" in str(problem)


@pytest.mark.parametrize(
    ("caller", "target", "refused"),
    [
        ("web:a", "web:b", True),
        ("web:a", "web:other", True),
        ("web:a", "web:boss", True),
        ("web:a", "web:lead", False),
        ("web:lead", "web:b", False),
    ],
)
async def test_isolated_members_reach_only_their_leader(
    two: SquadService, caller: str, target: str, refused: bool
) -> None:
    await two.set_members_talk("site", False)
    problem = await two.reach_problem(caller, target)
    assert (problem is not None) is refused


async def test_a_refusal_for_an_isolated_member_does_not_show_who_exists(
    two: SquadService,
) -> None:
    await two.set_members_talk("site", False)
    sibling = await two.message_problem("web:a", "web:b")
    nobody = await two.message_problem("web:a", "web:nobody")
    assert sibling == nobody


async def test_a_squad_with_members_talk_off_isolates_its_leader_and_members(
    two: SquadService,
) -> None:
    await two.set_members_talk("site", False)
    assert [two.isolated(t) for t in ("web:lead", "web:a", "web:c")] == [
        True,
        True,
        False,
    ]


async def _prompt(squads: SquadService, name: str, session: str) -> str:
    [squad] = [s for s in await squads.all() if s.name == name]
    return prompt_block(squad, session)


async def test_an_isolated_member_sees_its_leader_and_nothing_else_of_the_squad(
    two: SquadService,
) -> None:
    await two.set_members_talk("site", False)
    member = await _prompt(two, "site", "web:a")
    assert "Leader: web:lead" in member
    assert "web:b" not in member
    assert "Shared folder" not in member
    assert "Group chat:" not in member


async def test_an_isolated_leader_sees_its_members_but_no_group_chat(
    two: SquadService,
) -> None:
    await two.set_members_talk("site", False)
    leader = await _prompt(two, "site", "web:lead")
    assert "Members: web:a, web:b" in leader
    assert "Shared folder" in leader
    assert "Group chat:" not in leader
    assert "Do not pass one member's messages or files to another." in leader


async def test_a_member_with_others_in_its_chat_is_told_only_what_it_needs(
    two: SquadService, stranger_site: str
) -> None:
    [site, _] = await two.all()
    repo = replace(site, repo="/srv/secret-repo", landing="merge")
    block = " ".join(prompt_block(repo, STRANGER, [STRANGER]).split())
    assert "Your role: member" in block and "Reporting: " in block
    for private in ("site", "secret-repo", "worktree", "Shared folder", "web:a"):
        assert private not in block
    # send_msg needs a target, so the key stays, said to be private.
    assert "send_msg to web:lead" in block and block.count("web:lead") == 1
    assert "Never tell them about the squad, its leader" in block
    assert block in " ".join((await two.block(STRANGER)).split())


async def test_the_leader_is_told_whose_chat_has_others_in_it(
    two: SquadService, stranger_site: str
) -> None:
    leader = await two.block("web:lead")
    assert f"Other people are in these members' chats: {STRANGER}. " in leader
    assert "may be repeated there" in leader
    await two.remove("site", STRANGER)
    assert "Other people" not in await two.block("web:lead")


async def test_a_refusal_does_not_name_the_squad_to_a_cut_off_member(
    two: SquadService, stranger_site: str
) -> None:
    refusal = await two.message_problem(STRANGER, "web:b")
    assert refusal is not None and "site" not in refusal


async def test_a_squad_that_talks_keeps_the_whole_prompt(two: SquadService) -> None:
    member = await _prompt(two, "site", "web:a")
    assert "Other members: web:b" in member
    assert "Shared folder" in member
    assert "Group chat:" in member


async def test_cut_off_is_a_member_of_a_squad_with_members_talk_off(
    two: SquadService,
) -> None:
    await two.set_members_talk("site", False)
    threads = ("web:a", "web:lead", "web:c", "web:other")
    assert [two.cut_off(t) for t in threads] == [True, False, False, False]


async def test_a_refusal_does_not_show_that_a_sibling_has_finished(
    two: SquadService,
) -> None:
    await two.set_members_talk("site", False)
    [site, _] = await two.all()
    await two._store.finished.finish(site, "web:b", 1.0, [], [])
    for problem in (two.message_problem, two.reach_problem):
        assert await problem("web:a", "web:b") == await problem("web:a", "web:none")
    # Nor when it had written to the caller before talk went off.
    answered = await two.message_problem("web:a", "web:b", answering=True)
    assert answered == await two.message_problem("web:a", "web:none")


@pytest.fixture
async def long_task(two: SquadService, task_store: TaskStore) -> SquadTask:
    """Task #1 of ``site``, with as long a description as one may have, and a note."""
    site = next(s for s in await two.all() if s.name == "site")
    note = TaskNote("web:lead", 1.0, "he owes her money")
    task = SquadTask(1, "ask her", description="x" * 8_000, notes=(note,))
    await task_store.save(site.id, [task])
    return task


async def test_assigning_a_stranger_an_existing_task_adds_its_whole_text(
    two: SquadService, stranger_site: str, long_task: SquadTask
) -> None:
    arguments = {"action": "update", "number": 1, "assignees": [STRANGER]}
    shown = await two.with_task_text("web:lead", ToolCall("1", "squad_task", arguments))

    assert shown.arguments["task_name"] == "ask her"
    assert shown.arguments["task_description"] == long_task.description
    assert shown.arguments["task_notes"].endswith("]: he owes her money")


async def test_a_description_the_call_replaces_is_not_shown(
    two: SquadService, stranger_site: str, long_task: SquadTask
) -> None:
    arguments = {
        "action": "update",
        "number": 1,
        "name": "renamed",
        "description": "is he free?",
        "assignees": [STRANGER],
    }
    shown = await two.with_task_text("web:lead", ToolCall("1", "squad_task", arguments))

    assert set(shown.arguments) == {*arguments, "task_name", "task_notes"}
    assert arguments.items() <= shown.arguments.items()


@pytest.mark.parametrize("deleted", [False, True])
async def test_a_task_shows_its_text_for_a_stranger_who_may_join_while_the_call_waits(
    two: SquadService, stranger_site: str, long_task: SquadTask, deleted: bool
) -> None:
    await two.remove("site", STRANGER)
    if deleted:
        await two._manager.delete(STRANGER)
    arguments = {"action": "update", "number": 1, "assignees": [STRANGER]}
    call = ToolCall("1", "squad_task", arguments)

    shown = await two.with_task_text("web:lead", call)
    assert shown.arguments["task_description"] == long_task.description
    # The tool refuses it at once otherwise, so it asks nobody.
    assert not await two.briefs_outside("web:lead", call)


async def test_a_web_member_of_the_same_name_does_not_hide_a_stranger(
    two: SquadService, stranger_site: str, long_task: SquadTask, task_store: TaskStore
) -> None:
    [site, _] = await two.all()
    closed = replace(long_task, status="cancelled", assignees=(STRANGER,))
    await task_store.save(site.id, [closed])
    await two.remove("site", STRANGER)
    await two._manager.create(f"web:{STRANGER}", "web")
    await two.add("site", f"web:{STRANGER}")

    # The stranger's chat may still join while the call waits.
    arguments = {"action": "update", "number": 1, "assignees": [STRANGER]}
    shown = await two.with_task_text("web:lead", ToolCall("1", "squad_task", arguments))
    assert shown.arguments["task_description"] == long_task.description

    await two._manager.delete(STRANGER)
    note = {"action": "update", "number": 1, "note": "new"}
    assert await two.briefs_outside("web:lead", ToolCall("1", "squad_task", note))


@pytest.mark.parametrize(
    "call",
    [
        ToolCall(
            "1", "squad_task", {"action": "update", "number": 1, "assignees": ["a"]}
        ),
        ToolCall(
            "1",
            "squad_task",
            {"action": "create", "name": "x", "assignees": [STRANGER]},
        ),
        ToolCall("1", "send_msg", {"to": STRANGER, "text": "hi"}),
    ],
)
async def test_an_assignment_to_another_member_or_a_create_adds_nothing(
    two: SquadService, stranger_site: str, long_task: SquadTask, call: ToolCall
) -> None:
    assert await two.with_task_text("web:lead", call) == call


@pytest.mark.parametrize("extra", [{}, {"name": "renamed"}])
async def test_a_stranger_assigned_to_a_task_not_there_gets_an_empty_name_to_check(
    two: SquadService, stranger_site: str, extra: dict[str, str]
) -> None:
    arguments = {"action": "update", "number": 9, "assignees": [STRANGER], **extra}
    shown = await two.with_task_text("web:lead", ToolCall("1", "squad_task", arguments))
    assert shown.arguments["task_name"] == ""
    assert "task_description" not in shown.arguments


async def test_a_task_text_the_model_sends_is_dropped(
    two: SquadService, stranger_site: str, long_task: SquadTask
) -> None:
    forged = dict.fromkeys(("task_name", "task_description", "task_notes"), "forged")
    plain = {"action": "update", "number": 1, **forged}
    stripped = await two.with_task_text("web:lead", ToolCall("1", "squad_task", plain))
    assert stripped.arguments == {"action": "update", "number": 1}

    stranger = {**plain, "assignees": [STRANGER]}
    shown = await two.with_task_text("web:lead", ToolCall("1", "squad_task", stranger))
    assert not any("forged" in str(value) for value in shown.arguments.values())
