"""``/squad``: words and flags in, a plain reply out, over the real service."""

import pytest
from sqlalchemy.ext.asyncio import AsyncEngine

from chief.adapters.base import Message
from chief.agent.manager import SessionManager
from chief.persistence.board import BoardStore
from chief.persistence.db import make_session_factory
from chief.persistence.store import MessageStore
from chief.squads.board import Board
from chief.squads.command import SquadCommand
from chief.squads.service import SquadService
from chief.squads.tasks import TaskBoard
from chief.squads.text import CARD_WARNING
from tests.fakes import disk_settings
from tests.squads.test_board import FakeRouter
from tests.squads.test_service import HANDLE, manager, squads, state, told
from tests.squads.test_tasks import site, task_store, tasks

__all__ = ["manager", "site", "squads", "task_store", "tasks", "told"]  # fixtures


@pytest.fixture
def router(squads: SquadService) -> FakeRouter:
    return FakeRouter(squads)


@pytest.fixture
def command(
    squads: SquadService, engine: AsyncEngine, router: FakeRouter, tasks: TaskBoard
) -> SquadCommand:
    async def covered(thread_key: str) -> bool:
        return thread_key != "web:manual"

    board = Board(BoardStore(make_session_factory(engine)), squads, router)
    return SquadCommand(squads, covered, board, tasks)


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
    assert await run(command, "list") == "site: led by lead; members: a, api"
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
        ("dance", "/squad new"),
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


async def test_the_owner_runs_the_task_board(command: SquadCommand, site: None) -> None:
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
