"""``/squad``: words and flags in, a plain reply out, over the real service."""

import json

import pytest
from sqlalchemy.ext.asyncio import AsyncEngine

from chief.adapters.base import Message
from chief.agent.manager import SessionManager
from chief.budget import Budget
from chief.persistence.board import BoardStore
from chief.persistence.db import make_session_factory
from chief.persistence.store import MessageStore
from chief.squads.board import Board
from chief.squads.command import SquadCommand
from chief.squads.service import SquadService
from chief.squads.stopping import SquadStops
from chief.squads.text import CARD_WARNING
from tests.fakes import disk_settings
from tests.squads.test_board import FakeRouter
from tests.squads.test_service import HANDLE, manager, squads, state, told
from tests.squads.test_stopping import alerts, budget, stops, woken

__all__ = [
    "alerts",
    "budget",
    "manager",
    "squads",
    "stops",
    "told",
    "woken",
]  # fixtures


@pytest.fixture
def router(squads: SquadService) -> FakeRouter:
    return FakeRouter(squads)


@pytest.fixture
def command(
    squads: SquadService,
    engine: AsyncEngine,
    router: FakeRouter,
    stops: SquadStops,
) -> SquadCommand:
    async def covered(thread_key: str) -> bool:
        return thread_key != "web:manual"

    board = Board(BoardStore(make_session_factory(engine)), squads, router)
    return SquadCommand(squads, covered, board, stops)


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
    assert disk_settings("web:api") == {"model": "opus", "effort": "high"}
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
            "spent": 0.0,
            "limit": None,
            "uncosted": False,
        }
    ]
    peer = json.loads(await run(command, "list --json", sender="peer"))
    assert [squad["name"] for squad in peer] == ["site"]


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
    assert disk_settings("web:api") == {"model": "opus"}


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
