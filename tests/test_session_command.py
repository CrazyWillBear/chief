"""``/session``: words in, a plain reply out, over the real session manager."""

import asyncio
import json

import pytest

from chief.adapters.base import OWNER, Message
from chief.agent.manager import SessionManager
from chief.agent.restart_gate import TurnTicket
from chief.cron.service import CronService
from chief.persistence.store import MessageStore
from chief.session_command import SessionCommand
from chief.squads.service import SquadService
from tests.fakes import disk_settings
from tests.squads.test_service import (
    HANDLE,
    Told,
    manager,
    squads,
    state,
    told,
    woken,
)

__all__ = ["manager", "squads", "told", "woken"]  # fixtures


class FakeTicket:
    """A message's in-flight record, which these tests only hand around."""

    def started(self) -> None:
        """Do nothing."""

    def done(self) -> None:
        """Do nothing."""


class Turns:
    """Records the turns a command starts, in place of a dispatcher.

    ``release`` holds each turn open until it is set; ``fail`` makes a turn raise.
    """

    def __init__(self) -> None:
        self.tracked: list[tuple[Message, FakeTicket]] = []
        self.handled: list[tuple[Message, TurnTicket | None]] = []
        self.release = asyncio.Event()
        self.release.set()
        self.finished = asyncio.Event()
        self.cancelled = False
        self.fail = False

    def track(self, message: Message) -> TurnTicket:
        ticket = FakeTicket()
        self.tracked.append((message, ticket))
        return ticket

    async def handle(
        self, message: Message, *, ticket: TurnTicket | None = None
    ) -> None:
        self.handled.append((message, ticket))
        try:
            await self.release.wait()
            if self.fail:
                raise RuntimeError("boom")
        except asyncio.CancelledError:
            self.cancelled = True
            raise
        finally:
            self.finished.set()


@pytest.fixture
def turns() -> Turns:
    return Turns()


@pytest.fixture
def command(
    manager: SessionManager, squads: SquadService, turns: Turns
) -> SessionCommand:
    async def resume_pair(a: str, b: str) -> str:
        return f"resumed {a} and {b}"

    return SessionCommand(manager, squads, turns, frozenset({"opus"}), resume_pair)


async def run(command: SessionCommand, args: str, sender: str = OWNER) -> str:
    return await command.handle(args, Message("cli", sender, "cli:t", "/session"))


async def test_new_makes_a_web_session_on_the_asked_model(
    command: SessionCommand, manager: SessionManager
) -> None:
    reply = await run(command, "new bob --model opus --effort high")
    assert reply == "session bob created"
    assert await manager.channel("web:bob") == "web"
    assert disk_settings("web:bob") == {"model": "opus", "effort": "high"}


async def test_new_with_a_message_replies_before_its_turn_ends(
    command: SessionCommand, turns: Turns
) -> None:
    turns.release.clear()
    reply = await asyncio.wait_for(
        run(command, 'new bob --message "hello there"'), timeout=2
    )
    assert reply == "session bob created; its reply will appear in its web chat"
    [(message, ticket)] = turns.tracked
    assert (message.channel, message.sender, message.thread_key, message.text) == (
        "web",
        OWNER,
        "web:bob",
        "hello there",
    )
    turns.release.set()
    await asyncio.wait_for(turns.finished.wait(), timeout=2)
    assert turns.handled == [(message, ticket)]


async def test_shutdown_leaves_a_running_turn_to_the_dispatcher(
    command: SessionCommand, turns: Turns
) -> None:
    turns.release.clear()
    await run(command, "new bob --message hi")
    await asyncio.sleep(0)  # let the turn start and wait on ``release``
    assert len(turns.handled) == 1
    await asyncio.wait_for(command.aclose(), timeout=2)
    assert not turns.cancelled  # Dispatcher.aclose ends it, not this
    turns.release.set()


async def test_a_message_after_shutdown_is_tracked_but_no_turn_starts(
    command: SessionCommand, turns: Turns
) -> None:
    await command.aclose()
    reply = await run(command, "new bob --message hi")
    assert reply == "session bob created; its message will run after the restart"
    [(message, _)] = turns.tracked
    assert message.text == "hi"
    assert turns.handled == []


async def test_a_turn_that_raises_is_logged(
    command: SessionCommand, turns: Turns, caplog: pytest.LogCaptureFixture
) -> None:
    turns.fail = True
    await run(command, "new bob --message hi")
    await asyncio.wait_for(turns.finished.wait(), timeout=2)
    assert "turn failed" in caplog.text


async def test_a_members_first_message_goes_as_the_owners_mail(
    command: SessionCommand, squads: SquadService, turns: Turns, told: Told
) -> None:
    await squads.create("site", "lead")
    reply = await run(command, "new bob --squad site --message hi")
    assert reply == (
        "session bob created in squad site; its reply will appear in its web chat"
    )
    assert told == [("from the owner", "web:bob", "hi")]
    assert turns.tracked == []


async def test_new_in_a_squad_adds_the_session_to_it(
    command: SessionCommand, squads: SquadService
) -> None:
    await squads.create("site", "lead")
    reply = await run(command, "new bob --squad site --model opus --effort high")
    assert reply == "session bob created in squad site"
    assert disk_settings("web:bob") == {
        "model": "opus",
        "effort": "high",
        "tools": {"set": ["developer"]},
    }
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
        ("new Everyone", "chief uses that name itself"),
        ("new bob --model nope", "error: "),
        ("new a", "error: session 'a' already exists"),
        (
            "new bob --sessions",
            "the valid ones are --squad, --model, --effort, --message",
        ),
        ("delete nobody", "error: no session called 'nobody'"),
        ("delete a --model opus", "the valid ones are --keep-commands"),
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


@pytest.mark.parametrize("name", ["web:a", "a", HANDLE])
async def test_the_owner_guards_and_unguards_a_session(
    command: SessionCommand, manager: SessionManager, name: str
) -> None:
    thread = HANDLE if name == HANDLE else "web:a"
    short = thread.removeprefix("web:")
    assert await run(command, f"guard {name}") == f"session {short} is guarded"
    assert await manager._store.shielded(thread)
    lines = (await run(command, "list")).splitlines()
    [line] = [line for line in lines if f"] {thread} " in line]
    assert "(guarded)" in line

    assert await run(command, f"unguard {name}") == f"session {short} is not guarded"
    assert not await manager._store.shielded(thread)


async def test_guarding_is_for_the_owner_and_a_session_that_exists(
    command: SessionCommand, manager: SessionManager
) -> None:
    await run(command, "guard a")
    refused = "error: only the owner can change sessions"
    assert await run(command, "unguard a", sender="peer") == refused
    assert await run(command, "guard b", sender="system") == refused
    assert await manager._store.shielded("web:a")
    assert not await manager._store.shielded("web:b")
    assert await run(command, "guard nobody") == "error: no session called 'nobody'"


async def test_a_name_that_could_mean_two_sessions_is_refused_by_every_verb(
    command: SessionCommand, manager: SessionManager
) -> None:
    await run(command, "new dup")
    await manager._store.ensure_session("dup", "cli")
    ambiguous = (
        "error: 'dup' could mean dup or web:dup; name the one you mean by its full key"
    )
    assert await run(command, "guard dup") == ambiguous
    assert await run(command, "unguard dup") == ambiguous
    assert await run(command, "delete dup") == ambiguous
    assert not await manager._store.shielded("web:dup")
    assert await manager.channel("web:dup") == "web"
    assert await manager.channel("dup") == "cli"

    assert await run(command, "guard web:dup") == "session dup is guarded"
    assert await manager._store.shielded("web:dup")
    assert not await manager._store.shielded("dup")


async def test_a_guarded_session_is_deleted_only_once_unguarded(
    command: SessionCommand, manager: SessionManager
) -> None:
    await run(command, "guard a")
    refused = "error: it is guarded; unguard it first"
    assert await run(command, "delete a") == refused
    assert await manager.channel("web:a") == "web"

    await run(command, "unguard a")
    assert await run(command, "delete a") == "session a deleted"
    assert await manager.channel("web:a") is None


async def test_main_is_never_deleted_guarded_or_not(
    command: SessionCommand, manager: SessionManager
) -> None:
    for verb in ("guard", "unguard"):
        await run(command, f"{verb} main")
        assert await run(command, "delete main") == "error: Main can never be deleted"
    assert await manager.channel("web:main") == "web"


@pytest.mark.parametrize(
    ("thread", "channel"), [(HANDLE, "imessage"), ("cli:t", "cli")]
)
async def test_delete_takes_an_imessage_and_a_terminal_session(
    command: SessionCommand, manager: SessionManager, thread: str, channel: str
) -> None:
    await manager._store.ensure_session(thread, channel)
    assert await run(command, f"delete {thread}") == f"session {thread} deleted"
    assert await manager.channel(thread) is None


async def test_the_owner_verifies_a_session_and_that_guards_it_too(
    command: SessionCommand, manager: SessionManager
) -> None:
    assert await run(command, "verify a") == "session a is verified"
    assert await manager._store.verified("web:a")
    assert await manager._store.shielded("web:a")
    assert await run(command, "unverify a") == "session a is not verified"
    assert not await manager._store.verified("web:a")


async def test_a_verified_session_stays_guarded_until_it_is_unverified(
    command: SessionCommand, manager: SessionManager
) -> None:
    await run(command, "verify a")
    refused = "error: a verified session stays guarded"
    assert await run(command, "unguard a") == refused
    assert await manager._store.shielded("web:a")
    await run(command, "unverify a")
    assert await run(command, "unguard a") == "session a is not guarded"


async def test_only_the_owner_verifies_even_a_lead(
    command: SessionCommand, manager: SessionManager
) -> None:
    refused = "error: only the owner can change sessions"
    assert await run(command, "verify a", sender="lead") == refused
    assert await run(command, "verify a", sender="peer") == refused
    assert not await manager._store.verified("web:a")


async def test_a_delete_ends_the_chats_schedules_and_names_them(
    command: SessionCommand,
    manager: SessionManager,
    cron: CronService,
    store: MessageStore,
) -> None:
    await run(command, "new bob")
    wake = await cron.create(
        description="standup",
        spec="@every 60",
        wake_channel="web",
        wake_thread="web:bob",
        prompt="p",
    )
    run_id = await cron.create(
        description="backup",
        spec="@every 60",
        wake_channel="web",
        wake_thread="web:bob",
        command="ls",
    )

    reply = await run(command, "delete bob")

    assert reply == (
        "session bob deleted\n"
        "bob's schedules that ended:\n"
        f"#{wake} [@every 60] standup -> wakes web:bob\n"
        "bob's scheduled commands that ended:\n"
        f"#{run_id} [@every 60] backup -> runs `ls`"
    )
    assert await manager.channel("web:bob") is None
    assert await store.schedules_of("web:bob") == []


@pytest.mark.parametrize("flag", ["--keep-commands", "\u2014keep-commands"])
async def test_keep_commands_ends_the_wakes_and_keeps_the_commands(
    command: SessionCommand, cron: CronService, flag: str
) -> None:
    await run(command, "new bob")
    wake = await cron.create(
        description="standup",
        spec="@every 60",
        wake_channel="web",
        wake_thread="web:bob",
        prompt="p",
    )
    run_id = await cron.create(
        description="backup",
        spec="@every 60",
        wake_channel="web",
        wake_thread="web:bob",
        command="ls",
    )

    reply = await run(command, f"delete bob {flag}")

    assert reply == (
        "session bob deleted\n"
        f"bob's schedules that ended:\n#{wake} [@every 60] standup -> wakes web:bob"
    )
    assert [row.id for row in await cron.list_enabled()] == [run_id]


async def test_a_chat_without_schedules_gets_the_plain_reply(
    command: SessionCommand,
) -> None:
    await run(command, "new bob")

    assert await run(command, "delete bob") == "session bob deleted"


async def test_a_guarded_chat_with_schedules_still_says_to_unguard_it(
    command: SessionCommand, cron: CronService
) -> None:
    await run(command, "guard a")
    await cron.create(
        description="standup",
        spec="@every 60",
        wake_channel="web",
        wake_thread="web:a",
        prompt="p",
    )
    refused = "error: it is guarded; unguard it first"
    assert await run(command, "delete a") == refused
    assert await run(command, "delete a --keep-commands") == refused


async def test_a_name_with_a_space_deletes_with_its_schedules(
    command: SessionCommand, manager: SessionManager, cron: CronService
) -> None:
    await run(command, 'new "big bob"')
    await cron.create(
        description="standup",
        spec="@every 60",
        wake_channel="web",
        wake_thread="web:big bob",
        prompt="p",
    )

    reply = await run(command, 'delete "big bob"')

    assert reply.startswith("session big bob deleted\n")
    assert await manager.channel("web:big bob") is None
