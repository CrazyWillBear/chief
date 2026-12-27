"""``/session``: words in, a plain reply out, over the real session manager."""

import json
from dataclasses import dataclass, field

import pytest

from chief.adapters.base import OWNER, Message
from chief.agent.manager import SessionManager
from chief.session_command import SessionCommand
from chief.squads.service import SquadService
from tests.fakes import disk_settings
from tests.squads.test_service import manager, squads, state, told

__all__ = ["manager", "squads", "told"]  # fixtures


@dataclass
class Turns:
    """Records the messages a command runs as turns, in place of a dispatcher."""

    sent: list[Message] = field(default_factory=list)
    restarts: list[bool] = field(default_factory=list)

    async def handle(self, message: Message, *, fire_restart: bool = True) -> None:
        self.sent.append(message)
        self.restarts.append(fire_restart)


@pytest.fixture
def turns() -> Turns:
    return Turns()


@pytest.fixture
def command(
    manager: SessionManager, squads: SquadService, turns: Turns
) -> SessionCommand:
    return SessionCommand(manager, squads, turns, frozenset({"opus"}))


async def run(command: SessionCommand, args: str, sender: str = OWNER) -> str:
    return await command.handle(args, Message("cli", sender, "cli:t", "/session"))


async def test_new_makes_a_web_session_on_the_asked_model(
    command: SessionCommand, manager: SessionManager
) -> None:
    reply = await run(command, "new bob --model opus --effort high")
    assert reply == "session bob created"
    assert await manager.channel("web:bob") == "web"
    assert disk_settings("web:bob") == {"model": "opus", "effort": "high"}


async def test_new_with_a_message_runs_a_turn_in_that_session(
    command: SessionCommand, turns: Turns
) -> None:
    reply = await run(command, 'new bob --message "hello there"')
    assert reply == "session bob created; its reply is in its web chat"
    [sent] = turns.sent
    assert (sent.channel, sent.sender, sent.thread_key, sent.text) == (
        "web",
        OWNER,
        "web:bob",
        "hello there",
    )
    # A restart the turn asks for waits for this /session reply to go out first.
    assert turns.restarts == [False]


async def test_new_in_a_squad_adds_the_session_to_it(
    command: SessionCommand, squads: SquadService
) -> None:
    await squads.create("site", "lead")
    reply = await run(command, "new bob --squad site --model opus --effort high")
    assert reply == "session bob created in squad site"
    assert disk_settings("web:bob") == {"model": "opus", "effort": "high"}
    assert await state(squads) == {"site": ("web:lead", ["web:bob"])}


@pytest.mark.parametrize(
    ("args", "expected"),
    [
        ("new bob --squad nope", "error: no squad called 'nope'"),
        ('new bob --squad ""', "error: --squad needs a value"),
        ("new bob --squad site --model nope", "error: "),
        ("new a --squad site", "error: session 'a' already exists"),
    ],
)
async def test_a_bad_squad_new_creates_nothing_and_moves_nobody(
    command: SessionCommand,
    manager: SessionManager,
    squads: SquadService,
    args: str,
    expected: str,
) -> None:
    await squads.create("site", "lead")
    sessions, members = await manager.list_sessions(), await state(squads)
    assert expected in await run(command, args)
    assert await manager.list_sessions() == sessions
    assert await state(squads) == members


@pytest.mark.parametrize(
    ("args", "expected"),
    [
        ("new", "usage: /session new <name>"),
        ('new "-x"', "can't be a new name"),
        ("new bob --model nope", "error: "),
        ("new a", "error: session 'a' already exists"),
        (
            "new bob --sessions",
            "the valid ones are --squad, --model, --effort, --message",
        ),
        ("delete nobody", "error: no session called 'nobody'"),
        ("delete main", "error: this chat can't be deleted"),
        ("delete a --model opus", "it takes no flags"),
        ("list --json=yes", "--json takes no value"),
        ("dance", "usage: one of"),
        ("", "usage: one of"),
    ],
)
async def test_a_bad_command_says_why_and_changes_nothing(
    command: SessionCommand,
    manager: SessionManager,
    args: str,
    expected: str,
) -> None:
    before = await manager.list_sessions()
    assert expected in await run(command, args)
    assert await manager.list_sessions() == before


async def test_delete_removes_a_scratch_session(
    command: SessionCommand, manager: SessionManager
) -> None:
    await run(command, "new bob")
    assert await run(command, "delete bob") == "session bob deleted"
    assert await manager.channel("web:bob") is None


async def test_a_squad_leader_with_members_is_kept(
    command: SessionCommand, squads: SquadService, manager: SessionManager
) -> None:
    await squads.create("site", "lead")
    await squads.add("site", "a")
    reply = await run(command, "delete lead")
    assert reply.startswith("error: ")
    assert await manager.channel("web:lead") == "web"
    assert await state(squads) == {"site": ("web:lead", ["web:a"])}


async def test_list_names_each_session_and_marks_squad_members(
    command: SessionCommand, squads: SquadService
) -> None:
    await squads.create("site", "lead")
    await squads.add("site", "a")
    lines = (await run(command, "list")).splitlines()
    assert any(line.startswith("[web] web:a (in a squad) — ") for line in lines)
    assert any(line.startswith("[web] web:b — ") for line in lines)


async def test_list_json_is_the_sessions_as_data(
    command: SessionCommand, squads: SquadService
) -> None:
    await squads.create("site", "lead")
    await squads.add("site", "a")
    rows = {row["thread"]: row for row in json.loads(await run(command, "list --json"))}
    assert rows["web:a"]["squad"] is True
    assert rows["web:b"]["squad"] is False
    assert rows["web:a"]["channel"] == "web"


async def test_only_the_owner_changes_sessions_and_others_may_list(
    command: SessionCommand, manager: SessionManager
) -> None:
    reply = await run(command, "new bob", sender="peer")
    assert reply == "error: only the owner can change sessions"
    assert await manager.channel("web:bob") is None
    assert "[web] web:main" in await run(command, "list", sender="peer")
