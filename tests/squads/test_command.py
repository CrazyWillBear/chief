"""``/squad``: words and flags in, a plain reply out, over the real service."""

import pytest

from chief.adapters.base import Message
from chief.agent.manager import SessionManager
from chief.squads.command import SquadCommand
from chief.squads.service import SquadService
from chief.squads.text import CARD_WARNING
from tests.fakes import disk_settings
from tests.squads.test_service import HANDLE, manager, squads, state, told

__all__ = ["manager", "squads", "told"]  # fixtures


@pytest.fixture
def command(squads: SquadService) -> SquadCommand:
    async def covered(thread_key: str) -> bool:
        return thread_key != "web:manual"

    return SquadCommand(squads, covered)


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
