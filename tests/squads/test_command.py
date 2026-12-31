"""``/squad``: words and flags in, a plain reply out, over the real service."""

import json

import pytest
from sqlalchemy.ext.asyncio import AsyncEngine

from chief.adapters.base import Message
from chief.agent.manager import SessionManager
from chief.budget import Budget
from chief.cron.service import CronService
from chief.persistence.board import BoardStore
from chief.persistence.db import make_session_factory
from chief.persistence.store import MessageStore
from chief.squads.board import Board
from chief.squads.command import SquadCommand
from chief.squads.service import SquadService
from chief.squads.stopping import SquadStops
from chief.squads.tasks import TaskBoard
from chief.squads.text import CARD_WARNING, SHARES_INSTRUCTIONS, SquadError
from tests.fakes import disk_settings
from tests.squads.test_board import FakeRouter
from tests.squads.test_service import HANDLE, STRANGER, manager, squads, state, told
from tests.squads.test_stopping import alerts, budget, stops, woken
from tests.squads.test_tasks import site, task_store, tasks

__all__ = [  # fixtures
    "alerts",
    "budget",
    "manager",
    "site",
    "squads",
    "stops",
    "task_store",
    "tasks",
    "told",
    "woken",
]


@pytest.fixture
def router(squads: SquadService) -> FakeRouter:
    return FakeRouter(squads)


@pytest.fixture
def command(
    squads: SquadService,
    engine: AsyncEngine,
    router: FakeRouter,
    stops: SquadStops,
    tasks: TaskBoard,
) -> SquadCommand:
    async def covered(thread_key: str) -> bool:
        return thread_key != "web:manual"

    board = Board(BoardStore(make_session_factory(engine)), squads, router)
    return SquadCommand(squads, covered, board, stops, tasks)


async def run(
    command: SquadCommand,
    args: str,
    thread: str = "web:lead",
    channel: str = "web",
    sender: str = "owner",
) -> str:
    return await command.handle(args, Message(channel, sender, thread, "/squad"))


async def test_the_whole_family(command: SquadCommand, squads: SquadService) -> None:
    assert await run(command, "list") == "no squads"
    assert await run(command, "new site") == "squad site created, led by lead"
    assert await run(command, "add site a") == "a joined squad site"
    assert (
        await run(command, "add site api --model opus --effort high")
        == "api joined squad site (new session)"
    )
    assert disk_settings("web:api") == {
        "model": "opus",
        "effort": "high",
        "tools": {"set": ["developer"]},
    }
    assert (
        await run(command, "list")
        == "squad site: led by lead; members: a, api; spent $0.00, no limit"
    )
    assert await run(command, "rename site shop") == "squad site is now called shop"
    assert (
        await run(command, "leader shop a")
        == "a now leads squad shop; lead stays as a member"
    )
    assert await run(command, "remove shop api") == "api left squad shop"
    assert (
        await run(command, "remove shop lead")
        == "lead left squad shop; it had no members left, so it is deleted"
    )
    assert await state(squads) == {}


async def test_new_can_name_a_leader_to_create(
    command: SquadCommand, squads: SquadService
) -> None:
    reply = await run(command, "new --leader boss --model opus")
    assert reply == "squad squad-1 created, led by boss (new session)"
    assert disk_settings("web:boss") == {"model": "opus"}


async def test_new_warns_when_auto_mode_does_not_cover_the_leader(
    command: SquadCommand,
) -> None:
    reply = await run(command, "new site --leader manual")
    assert reply == (f"squad site created, led by manual (new session)\n{CARD_WARNING}")


async def test_new_from_a_chat_with_no_row_yet(
    command: SquadCommand, squads: SquadService, manager: SessionManager
) -> None:
    assert "led by fresh" in await run(command, "new site", thread="web:fresh")
    assert await manager.channel("web:fresh") == "web"


async def test_new_can_add_members_in_one_go(
    command: SquadCommand, squads: SquadService
) -> None:
    reply = await run(command, 'new site --members "a, api ,"')
    assert reply == ("squad site created, led by lead; members: a, api (new session)")
    assert await state(squads) == {"site": ("web:lead", ["web:a", "web:api"])}


@pytest.mark.parametrize("members", ["fresh,lead", "lead,fresh"])
async def test_a_bad_member_leaves_no_squad_and_no_session(
    command: SquadCommand,
    squads: SquadService,
    manager: SessionManager,
    members: str,
) -> None:
    before = await manager.list_sessions()
    reply = await run(command, f"new site --members {members}")
    assert reply.startswith("error: ")
    assert await state(squads) == {}
    assert await manager.list_sessions() == before


async def test_list_json_is_the_squads_as_data(
    command: SquadCommand, squads: SquadService
) -> None:
    assert await run(command, "list --json") == "[]"
    await run(command, "new site --members a")
    assert json.loads(await run(command, "list --json")) == [
        {
            "name": "site",
            "leader": "web:lead",
            "members": ["web:a"],
            "stopped": False,
            "spent": 0.0,
            "limit": None,
            "uncosted": False,
        }
    ]
    await run(command, "stop site")
    [row] = json.loads(await run(command, "list --json"))
    assert row["stopped"] is True
    peer = json.loads(await run(command, "list --json", sender="peer"))
    assert [squad["name"] for squad in peer] == ["site"]


async def test_delete_says_how_many_guarded_sessions_it_skipped(
    command: SquadCommand, manager: SessionManager
) -> None:
    await run(command, "new site --leader lead --members one,two,three")
    for thread in ("web:one", "web:two"):
        await manager.set_shielded(thread, True)
    assert await run(command, "delete site --sessions") == (
        "squad site deleted, with the sessions made for it: three; "
        "skipped 2 guarded: one, two"
    )
    assert await manager.channel("web:one") == "web"


async def test_delete_keeps_sessions_unless_told_otherwise(
    command: SquadCommand, manager: SessionManager
) -> None:
    await run(command, "new site")
    await run(command, "add site one")
    assert await run(command, "delete site") == "squad site deleted; its sessions stay"
    await run(command, "new site")
    await run(command, "add site two")
    assert (
        await run(command, "delete site --sessions")
        == "squad site deleted, with the sessions made for it: two"
    )
    assert await manager.channel("web:one") == "web"
    assert await manager.channel("web:two") is None


async def test_names_with_spaces_and_apostrophes(
    command: SquadCommand, squads: SquadService
) -> None:
    assert "created" in await run(command, 'new "Bob\'s site"')
    assert "joined" in await run(command, "add “bob's site” “the api”")
    assert await state(squads) == {"Bob's site": ("web:lead", ["web:the api"])}


@pytest.mark.parametrize("flag", ["--model opus", "—model opus", "--model=opus"])
async def test_flag_spellings_a_phone_produces(
    command: SquadCommand, flag: str
) -> None:
    await run(command, "new site")
    assert "joined" in await run(command, f"add site api {flag}")
    assert disk_settings("web:api")["model"] == "opus"


@pytest.mark.parametrize(
    ("args", "expected"),
    [
        ("add site api --modle opus", "--model, --effort"),
        ("new x --sessions", "--leader, --model, --effort"),
        ("remove site a --model opus", "takes no flags"),
        ("add site api --model", "--model needs a value"),
        ("add site api --model --effort high", "--model needs a value"),
        ("delete site --sessions=yes", "--sessions takes no value"),
        ('add site "api', "quote"),
        ("add site", "usage: /squad add"),
        ("add site a b", "usage: /squad add"),
        ("add nope a", "no squad called 'nope'"),
        ("stop site extra", "usage: /squad stop [squad]"),
        ("resume --force", "it takes no flags"),
        ("dance", "/squad new"),
        ("new x --members ,", "--members needs a value"),
        ("list --json=yes", "--json takes no value"),
        ("list --sessions", "the valid ones are --json"),
        ("limit site", "usage: /squad limit"),
        ("limit site 5 6", "usage: /squad limit"),
        ("", "/squad new"),
    ],
)
async def test_a_bad_command_says_what_is_valid_and_changes_nothing(
    command: SquadCommand,
    squads: SquadService,
    manager: SessionManager,
    args: str,
    expected: str,
) -> None:
    await run(command, "new site")
    before = await manager.list_sessions()
    assert expected in await run(command, args)
    assert await state(squads) == {"site": ("web:lead", [])}
    assert await manager.list_sessions() == before


async def test_a_terminal_must_name_a_leader(
    command: SquadCommand, squads: SquadService
) -> None:
    reply = await run(command, "new site", "cli:t", "cli")
    assert "--leader" in reply
    assert "created" in await run(command, "new site --leader lead", "cli:t", "cli")


async def test_only_the_owner_changes_squads(
    command: SquadCommand, squads: SquadService
) -> None:
    await run(command, "new site")
    for sender in ("system", "peer"):
        reply = await run(command, "delete site", sender=sender)
        assert reply == "error: only the owner can change squads"
        assert "led by lead" in await run(command, "list", sender=sender)
    assert await state(squads) == {"site": ("web:lead", [])}


async def test_an_imessage_thread_leads_the_squad_it_makes(
    command: SquadCommand,
) -> None:
    assert f"led by {HANDLE}" in await run(command, "new site", HANDLE, "imessage")


async def test_a_chat_with_others_joins_and_leaves_by_command_once_members_cannot_talk(
    command: SquadCommand, squads: SquadService, manager: SessionManager
) -> None:
    await run(command, "new site")
    assert "can't be a member while" in await run(command, f"add site {STRANGER}")
    await squads.set_members_talk("site", False)
    joined = await run(command, f"add site {STRANGER}")
    assert "joined squad site" in joined and "Instructions.md" not in joined
    assert "left squad site" in await run(command, f"remove site {STRANGER}")
    assert await manager.channel(STRANGER) == "imessage"


async def test_the_owner_is_told_when_others_could_learn_the_squads_instructions(
    command: SquadCommand, squads: SquadService
) -> None:
    await run(command, "new site")
    await squads.set_members_talk("site", False)
    await squads.set_instructions("site", "Ship on Fridays.", "")
    assert SHARES_INSTRUCTIONS in await run(command, f"add site {STRANGER}")
    assert "Instructions.md" not in await run(command, "add site a")


@pytest.mark.parametrize(
    ("name", "typed"),
    [("site", "site"), ("the site", '"the site"'), ("the site", "“the site”")],
)
async def test_a_post_keeps_its_text_as_typed(
    command: SquadCommand, store: MessageStore, name: str, typed: str
) -> None:
    await run(command, f'new "{name}"')
    text = "“quote”  it's --odd\n\n  indented"
    assert "posted p-" in await run(command, f"post {typed} {text}")
    [row] = await store.unread_mail("web:lead")
    assert row.sender_label == "owner" and f"\n{text}\n" in row.text


async def test_only_the_owner_posts_with_the_command(
    command: SquadCommand, store: MessageStore, router: FakeRouter
) -> None:
    await run(command, "new site")
    for sender in ("system", "peer"):
        assert "only the owner" in await run(command, "post site hi", sender=sender)
    for bad in ("post", "post site", "post nope hi", "post site @zed"):
        assert await run(command, bad) != "" and router.woken == []
    assert "usage: /squad post" in await run(command, "post site")
    assert await store.unread_mail("web:lead") == []


async def test_stop_and_resume_a_squad_and_list_it(
    command: SquadCommand, squads: SquadService
) -> None:
    await run(command, "new site")
    await run(command, "add site a")
    assert (
        await run(command, "stop")
        == "squad site stopped; its members are held until /squad resume"
    )
    assert (
        await run(command, "list")
        == "squad site (stopped): led by lead; members: a; spent $0.00, no limit"
    )
    assert await run(command, "stop") == "squad site is already stopped"
    assert await run(command, "resume") == "squad site resumed"
    assert (
        await run(command, "list")
        == "squad site: led by lead; members: a; spent $0.00, no limit"
    )
    assert await run(command, "resume") == "squad site is not stopped"


async def test_stop_names_a_squad_from_any_thread(
    command: SquadCommand, squads: SquadService
) -> None:
    await run(command, "new site")
    assert await run(command, "stop site", "web:other") == (
        "squad site stopped; its members are held until /squad resume"
    )
    assert await run(command, "stop", "web:other") == (
        "error: name a squad: this chat is in none"
    )
    assert await run(command, "stop nope") == (
        "error: no squad called 'nope' (squads: site)"
    )


async def test_an_imessage_leader_stops_and_resumes_its_squad(
    command: SquadCommand, squads: SquadService
) -> None:
    await run(command, "new site", HANDLE, "imessage")
    assert "stopped" in await run(command, "stop", HANDLE, "imessage")
    assert [s.stopped for s in await squads.all()] == [True]
    assert await run(command, "resume", HANDLE, "imessage") == "squad site resumed"
    assert [s.stopped for s in await squads.all()] == [False]


async def test_only_the_owner_stops_or_resumes_a_squad(
    command: SquadCommand, squads: SquadService
) -> None:
    await run(command, "new site")
    for sender in ("system", "peer"):
        for verb in ("stop", "resume"):
            reply = await run(command, verb, sender=sender)
            assert reply == "error: only the owner can change squads"
    assert await state(squads) == {"site": ("web:lead", [])}
    assert [s.stopped for s in await squads.all()] == [False]


async def proxy(
    command: SquadCommand, args: str, thread: str = "web:lead", sender: str = "owner"
) -> str:
    return await command.proxy(args, Message("web", sender, thread, "/proxy"))


async def test_both_proxy_commands_change_the_same_setting(
    command: SquadCommand, squads: SquadService
) -> None:
    direct = "lead reaches the owner directly"
    assert await proxy(command, "") == direct
    await run(command, "new site")

    assert await proxy(command, "on") == "lead reaches the owner through main"
    assert await run(command, "proxy site") == "lead reaches the owner through main"
    assert await run(command, "proxy site off") == direct
    assert await proxy(command, "") == direct
    assert (
        await run(command, "proxy site other") == "lead reaches the owner through other"
    )
    assert await squads.proxy_of("web:lead") == "web:other"


async def test_a_refused_proxy_says_why(command: SquadCommand) -> None:
    assert await proxy(command, "lead") == "error: lead can't be its own proxy"
    assert (await proxy(command, "on now")).startswith("usage: /proxy")
    assert "unknown flag" in await proxy(command, "--on")
    assert "no squad called" in await run(command, "proxy nope on")


async def test_only_the_owner_sets_a_proxy_by_command(
    command: SquadCommand, squads: SquadService
) -> None:
    await run(command, "new site")
    for reply in (
        await proxy(command, "on", sender="system"),
        await run(command, "proxy site on", sender="system"),
    ):
        assert reply.startswith("error: only the owner")
    assert await squads.proxy_of("web:lead") is None


async def test_joining_as_a_member_says_that_the_proxy_went(
    command: SquadCommand, squads: SquadService
) -> None:
    await run(command, "new site")
    await proxy(command, "on", thread="web:a")
    joined = await run(command, "add site a")
    assert joined.startswith("a joined squad site; a no longer has a proxy")
    await proxy(command, "on")
    demoted = await run(command, "leader site a")
    assert "lead no longer has a proxy" in demoted
    assert "no longer" not in await run(command, "add site b")


async def test_new_names_each_member_that_lost_its_proxy(
    command: SquadCommand, squads: SquadService
) -> None:
    await proxy(command, "on", thread="web:a")
    await proxy(command, "other", thread="web:b")
    assert await run(command, "new site --members a,b,fresh") == (
        "squad site created, led by lead; members: a, b, fresh (new session); "
        "a, b no longer have a proxy: a squad's member reaches the owner through "
        "its leader"
    )
    assert await squads.proxies() == {}


async def test_a_refused_member_gives_the_ones_before_it_their_proxies_back(
    command: SquadCommand, squads: SquadService
) -> None:
    await proxy(command, "on", thread="web:a")
    await proxy(command, "other", thread="web:b")
    before = await squads.proxies()
    reply = await run(command, "new site --members a,b,lead")
    assert reply.startswith("error: lead is already in squad site")
    assert await state(squads) == {}
    assert await squads.proxies() == before


async def test_a_proxy_that_cannot_be_given_back_hides_neither_error_nor_the_rest(
    command: SquadCommand,
    squads: SquadService,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    await proxy(command, "other", thread="web:a")
    await proxy(command, "on", thread="web:b")
    set_proxy = squads.set_proxy

    async def only_b(
        who: str, through: str, channel: str | None = None
    ) -> tuple[str, str | None]:
        if who == "web:a":
            raise SquadError("there is no session called 'web:other'")
        return await set_proxy(who, through, channel)

    monkeypatch.setattr(squads, "set_proxy", only_b)
    reply = await run(command, "new site --members a,b,lead")
    assert reply.startswith("error: lead is already in squad site")
    assert await squads.proxies() == {"web:b": "web:main"}
    assert "web:a" in caplog.text and "no session called" in caplog.text


async def test_the_owner_runs_the_task_board(
    command: SquadCommand, site: None, store: MessageStore
) -> None:
    assert await run(command, "tasks site") == "no tasks"
    draft = 'tasks site add "draft" --desc "a first pass" --assign a'
    assert await run(command, draft) == "#1 assigned to a; they're being woken now."
    review = "tasks site add review --after 1 --assign b"
    assert await run(command, review) == (
        "#2 assigned to b. Waiting on #1. "
        "They'll be woken automatically when it's done."
    )
    assert await run(command, "tasks site") == (
        "#1 [todo] draft (a)\n#2 [waiting on #1] review (b)"
    )
    assert await run(command, "tasks site #1") == await run(command, "tasks site 1")
    assert "a first pass" in await run(command, "tasks site 1")
    await run(command, "tasks site edit 1 --name final --status done")
    assert (
        await run(command, "tasks site") == "#1 [done] final (a)\n#2 [todo] review (b)"
    )
    await run(command, "tasks site edit 1 --status todo")
    await run(command, "tasks site edit 1 --status done --note shipped")
    first, _, again, _ = await store.unread_mail("web:b")
    assert "#1 final: no completion note" in first.text
    assert "#1 final: shipped" in again.text
    await run(command, "tasks site edit 2 --after none --assign none")
    assert await run(command, "tasks site 2") == "#2 [todo] review"


@pytest.mark.parametrize(
    ("args", "expected"),
    [
        ("tasks", "usage: /squad tasks"),
        ("tasks site add a b", "usage: /squad tasks"),
        ("tasks site add", "expected /squad tasks"),
        ("tasks site add a --name b", "expected /squad tasks"),
        ("tasks site edit", "expected /squad tasks"),
        ("tasks site edit x", "'x' is not a task number"),
        ("tasks site edit 9 --status done", "there is no task #9"),
        ("tasks site 1 --status done", "expected /squad tasks"),
        ("tasks site add a --after 9", "there is no task #9 to depend on"),
        ("tasks site add a --after 1,y", "'y' is not a task number"),
        ("tasks site add a --assign nobody", "nobody"),
        ("tasks site add a --status waiting", "only code sets waiting"),
        ("tasks site add a --status", "--status needs a value"),
        ("tasks nope", "no squad called 'nope'"),
    ],
)
async def test_a_bad_task_command_says_what_is_valid_and_changes_nothing(
    command: SquadCommand, site: None, args: str, expected: str
) -> None:
    assert expected in await run(command, args)
    assert await run(command, "tasks site") == "no tasks"


async def test_only_the_owner_runs_the_task_board(
    command: SquadCommand, site: None
) -> None:
    for sender in ("system", "peer"):
        for args in ("tasks site", "tasks site add a"):
            reply = await run(command, args, sender=sender)
            assert reply == "error: only the owner can change squads"


async def test_limit_sets_shows_and_clears_the_squads_spend_limit(
    command: SquadCommand, squads: SquadService
) -> None:
    await run(command, "new site")
    assert await run(command, "limit site 5") == "squad site limit set to $5.00"
    assert (
        await run(command, "list")
        == "squad site: led by lead; members: none yet; spent $0.00, limit $5.00"
    )
    assert await run(command, "limit site off") == "squad site has no spend limit"
    assert [s.limit_usd for s in await squads.all()] == [None]


@pytest.mark.parametrize("value", ["0", "-1", "nan", "inf", "1e400", "five", "$5"])
async def test_a_bad_limit_is_refused_and_changes_nothing(
    command: SquadCommand, squads: SquadService, value: str
) -> None:
    await run(command, "new site")
    reply = await run(command, f"limit site {value}")
    assert reply.startswith("error: ") and "or off" in reply
    assert [s.limit_usd for s in await squads.all()] == [None]


async def test_only_the_owner_sets_a_limit(command: SquadCommand) -> None:
    await run(command, "new site")
    for sender in ("system", "peer"):
        reply = await run(command, "limit site 5", sender=sender)
        assert reply == "error: only the owner can change squads"


async def test_a_limit_the_spend_already_reaches_stops_the_squad(
    command: SquadCommand, squads: SquadService, budget: Budget
) -> None:
    await run(command, "new site")
    [squad] = await squads.all()
    await budget.record("web:lead", 3.0, squad.key)

    assert await run(command, "limit site 2") == (
        "squad site limit set to $2.00; its spend already reaches it, so it is stopped"
    )
    assert await run(command, "resume") == (
        "error: squad site is at its $2.00 limit: raise it with "
        "/squad limit site <usd|off> first"
    )


async def test_list_totals_each_squads_spend_and_notes_uncosted_calls(
    command: SquadCommand, squads: SquadService, budget: Budget
) -> None:
    await run(command, "new site --members a")
    [squad] = await squads.all()
    await budget.record("web:a", 1.25, squad.key)
    await budget.record("web:a", 0.0, squad.key)

    assert await run(command, "list") == (
        "squad site: led by lead; members: a; spent $1.25, no limit; "
        "some calls report no cost"
    )
    [row] = json.loads(await run(command, "list --json"))
    assert (row["spent"], row["limit"], row["uncosted"]) == (1.25, None, True)


async def test_the_limit_and_resume_commands_the_owner_is_told_take_a_quoted_name(
    command: SquadCommand, squads: SquadService, budget: Budget
) -> None:
    await run(command, 'new "my site"')
    [squad] = await squads.all()
    await budget.record("web:lead", 3.0, squad.key)
    assert await run(command, 'limit "my site" 2') == (
        "squad my site limit set to $2.00; its spend already reaches it, "
        "so it is stopped"
    )
    assert await run(command, 'resume "my site"') == (
        'error: squad my site is at its $2.00 limit: raise it with /squad limit "my '
        'site" <usd|off> first'
    )
    assert await run(command, 'limit "my site" off') == (
        "squad my site has no spend limit"
    )
    assert await run(command, 'resume "my site"') == "squad my site resumed"


async def test_add_can_make_a_temporary_session_and_start_it_on_its_job(
    command: SquadCommand, squads: SquadService, told: list[tuple[str, str, str]]
) -> None:
    await run(command, "new site --members b")
    reply = await run(command, 'add site job --temporary --message "count the files"')
    assert reply == "job joined squad site (new session)"
    [site] = await squads.all()
    assert site.temporary == {"web:job"}
    assert told == [("from the owner", "web:job", "count the files")]


async def test_a_temporary_session_must_be_new_and_have_a_job(
    command: SquadCommand, squads: SquadService, manager: SessionManager
) -> None:
    await run(command, "new site --members b")
    reply = await run(command, "add site job --temporary")
    assert "needs a first message" in reply
    assert await manager.channel("web:job") is None
    reply = await run(command, "add site a --temporary --message go")
    assert "only a new session can be temporary" in reply
    assert await state(squads) == {"site": ("web:lead", ["web:b"])}


async def test_delete_with_sessions_ends_their_schedules_and_names_them(
    command: SquadCommand,
    manager: SessionManager,
    cron: CronService,
    store: MessageStore,
) -> None:
    await run(command, "new site --leader lead --members one,two")
    wake = await cron.create(
        description="digest",
        spec="@every 60",
        wake_channel="web",
        wake_thread="web:two",
        prompt="p",
    )
    run_row = await cron.create(
        description="backup",
        spec="@every 60",
        wake_channel="web",
        wake_thread="web:two",
        command="ls",
    )

    reply = await run(command, "delete site --sessions")

    assert reply == (
        "squad site deleted, with the sessions made for it: one, two\n"
        "two's schedules that ended:\n"
        f"#{wake} [@every 60] digest -> wakes web:two\n"
        "two's scheduled commands that ended:\n"
        f"#{run_row} [@every 60] backup -> runs `ls`"
    )
    assert await manager.channel("web:two") is None
    assert await store.schedules_of("web:two") == []


async def test_delete_with_keep_commands_keeps_the_command_and_ends_the_wake(
    command: SquadCommand, cron: CronService
) -> None:
    await run(command, "new site --leader lead --members one,two")
    wake = await cron.create(
        description="digest",
        spec="@every 60",
        wake_channel="web",
        wake_thread="web:two",
        prompt="p",
    )
    run_row = await cron.create(
        description="backup",
        spec="@every 60",
        wake_channel="web",
        wake_thread="web:two",
        command="ls",
    )

    reply = await run(command, "delete site --sessions --keep-commands")

    assert reply == (
        "squad site deleted, with the sessions made for it: one, two\n"
        "two's schedules that ended:\n"
        f"#{wake} [@every 60] digest -> wakes web:two"
    )
    assert [row.id for row in await cron.list_enabled()] == [run_row]


async def test_delete_with_sessions_and_no_schedules_gives_the_plain_reply(
    command: SquadCommand,
) -> None:
    await run(command, "new site --leader lead --members one,two")
    assert (
        await run(command, "delete site --sessions")
        == "squad site deleted, with the sessions made for it: one, two"
    )


async def test_delete_without_sessions_keeps_their_schedules(
    command: SquadCommand, cron: CronService, store: MessageStore
) -> None:
    await run(command, "new site --leader lead --members one")
    await cron.create(
        description="digest",
        spec="@every 60",
        wake_channel="web",
        wake_thread="web:one",
        prompt="p",
    )

    assert await run(command, "delete site") == "squad site deleted; its sessions stay"
    assert len(await store.schedules_of("web:one")) == 1


async def test_delete_of_a_name_with_a_space_ends_its_schedules(
    command: SquadCommand, manager: SessionManager, cron: CronService
) -> None:
    await run(command, 'new "big site" --leader lead --members one')
    wake = await cron.create(
        description="digest",
        spec="@every 60",
        wake_channel="web",
        wake_thread="web:one",
        prompt="p",
    )

    reply = await run(command, 'delete "big site" --sessions')

    assert reply == (
        "squad big site deleted, with the sessions made for it: one\n"
        "one's schedules that ended:\n"
        f"#{wake} [@every 60] digest -> wakes web:one"
    )
    assert await manager.channel("web:one") is None
