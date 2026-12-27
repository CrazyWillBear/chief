"""The task board through the real daemon: wakes, a restart, the prompt, the stall.

Like ``test_board_daemon``, only the model and the device transports are fakes.
"""

import json
from pathlib import Path
from typing import Any

from chief.adapters.base import SYSTEM, Message
from chief.boot.app import App
from chief.provider.base import ProviderEvent
from tests.boot.test_auto_mode_checks import write
from tests.fakes import FakeProvider, text_turn, tool_turn
from tests.peers.test_peers import killed, rebooted
from tests.squads.test_board_daemon import (
    IS,
    LEAD,
    A,
    B,
    bodies,
    provider_for,
    settled,
    squad_of_three,
    turn,
)
from tests.squads.test_squad_daemon import on_web
from tests.squads.test_squad_tool import answer, next_card, results

STALL = "Nothing in the squad is running"


def tool(action: str, **arguments: Any) -> list[ProviderEvent]:
    """Script entry: the model calls ``squad_task`` with these arguments."""
    return tool_turn("squad_task", {"action": action, **arguments})


def runs(provider: FakeProvider, thread: str) -> int:
    """How many model calls a thread's turns have made."""
    return sum(
        IS[thread] in json.dumps(messages, default=str) for messages in provider.calls
    )


async def reminders(app: App) -> int:
    """How many stall reminders the leader has been sent."""
    return sum(STALL in body for _, body in await bodies(app, LEAD))


async def test_a_finish_releases_the_dependent_task_once_and_tells_the_leader(
    tmp_path: Path, sock_path: Path
) -> None:
    provider = provider_for(
        {
            LEAD: [
                tool("create", name="draft", assignees=[A]),
                tool("create", name="review", assignees=[B], depends_on=[1]),
                text_turn("ok"),
                text_turn("noted"),
                text_turn("spare"),
            ],
            A: [
                tool("update", number=1, status="done", result="drafted"),
                text_turn("done"),
            ],
            B: [text_turn("on it")],
        }
    )
    async with squad_of_three(tmp_path, sock_path, provider) as app:
        app.dispatcher.hold([A])  # A's task waits until the leader has made #2
        await app.dispatcher.handle(Message("web", SYSTEM, LEAD, "go"))
        assert await app.store.load(B) == []
        app.dispatcher.release(A)
        await settled(app)

        assert [label for label, _ in await bodies(app, B)] == ["peer", "lead"]
        assert runs(provider, B) == 1
        # B's stop notice is mail too; A's finish is one message, with no notice.
        mail = await app.store.read_mail(LEAD, "peer", 10)
        [note] = [row for row in mail if row.sender.startswith(A)]
        assert note.sender == A


async def test_a_task_saved_before_a_crash_is_read_once_after_it(
    tmp_path: Path, sock_path: Path
) -> None:
    provider = provider_for(
        {
            LEAD: [
                tool("create", name="draft", assignees=[B]),
                *[text_turn("ok") for _ in range(3)],
            ],
            B: [text_turn("after the copy")],
        }
    )
    async with squad_of_three(tmp_path, sock_path, provider) as app:
        app.dispatcher.hold([B])  # it dies after the save, before the wake's turn
        await app.dispatcher.handle(Message("web", SYSTEM, LEAD, "go"))
        left = killed(tmp_path, "dead")
        app.dispatcher.release(B)  # the fixture waits for every wake on its way out

    # The leader hears that B stopped, and that the squad stalled.
    second = provider_for({B: [text_turn("read")], LEAD: [text_turn("ok")] * 2})
    async with rebooted(left, sock_path, second) as app:
        assert [label for label, _ in await bodies(app, B)] == ["lead"]
        await settled(app)
        assert runs(second, B) == 1

    third = provider_for({B: [text_turn("again")]})
    async with rebooted(left, sock_path, third) as app:
        assert third.calls == []
        assert len(await bodies(app, B)) == 1


async def test_a_compacted_member_is_told_its_open_task_in_its_next_prompt(
    tmp_path: Path, sock_path: Path
) -> None:
    provider = provider_for(
        {
            LEAD: [
                tool("create", name="draft", assignees=[A]),
                *[text_turn("ok") for _ in range(4)],
            ],
            A: [
                text_turn("working"),
                text_turn("still"),
                text_turn("the note"),  # the compaction's summary
                text_turn("next"),
            ],
        }
    )
    overrides = {"compaction_keep_chat": 1, "compaction_keep_recent": 1}
    async with squad_of_three(tmp_path, sock_path, provider, **overrides) as app:
        await turn(app, LEAD)
        await turn(app, A, "more")
        assert "compacted" in await on_web(app, "/compact", A)
        await turn(app, A, "next")
        last_for_a = [c for c in provider.calls if IS[A] in json.dumps(c, default=str)]
        assert "draft (a)" in str(last_for_a[-1][0]["content"])


async def test_a_stalled_squad_is_reminded_once_and_again_only_after_a_change(
    tmp_path: Path, sock_path: Path
) -> None:
    provider = provider_for(
        {
            LEAD: [
                tool("create", name="draft", assignees=[A]),
                # A stops without closing #1: the leader hears that, and the
                # reminder, then the owner's edit and a second reminder.
                *[text_turn("noted") for _ in range(6)],
            ],
            A: [text_turn("working")],
        }
    )
    async with squad_of_three(tmp_path, sock_path, provider) as app:
        await turn(app, LEAD)
        assert await reminders(app) == 1
        await on_web(app, "/squad tasks site edit 1 --desc v2")
        await settled(app)
        assert await reminders(app) == 2


async def test_a_running_member_or_an_owner_card_holds_the_stall_reminder(
    tmp_path: Path, sock_path: Path
) -> None:
    out = tmp_path / "out.txt"
    provider = provider_for(
        {
            LEAD: [
                tool("create", name="draft", assignees=[A]),
                text_turn("ok"),
                text_turn("noted"),
                text_turn("spare"),
            ],
            A: [write(out), text_turn("written")],
        }
    )
    async with squad_of_three(tmp_path, sock_path, provider, gate_approved=()) as app:
        await app.dispatcher.handle(Message("web", SYSTEM, LEAD, "go"))
        # A's turn waits on the owner's answer, shown in its leader's chat.
        card = await next_card(app, LEAD)
        assert await reminders(app) == 0
        answer(app, LEAD, f"yes {card}")
        await settled(app)
        assert out.read_text() == "x"
        assert await reminders(app) == 1


async def test_a_squad_with_no_open_task_is_never_reminded(
    tmp_path: Path, sock_path: Path
) -> None:
    provider = provider_for({LEAD: [text_turn("hi")], A: [text_turn("hi")]})
    async with squad_of_three(tmp_path, sock_path, provider) as app:
        await turn(app, A, "hi")
        await turn(app, LEAD, "hi")
        assert await reminders(app) == 0


async def test_removing_a_member_unassigns_it_and_tells_the_leader(
    tmp_path: Path, sock_path: Path
) -> None:
    provider = provider_for(
        {
            LEAD: [
                tool("create", name="draft", assignees=[A]),
                text_turn("ok"),
                text_turn("noted"),
                text_turn("spare"),
                tool("list"),
                text_turn("listed"),
            ],
            A: [text_turn("working")],
        }
    )
    async with squad_of_three(tmp_path, sock_path, provider) as app:
        await turn(app, LEAD)
        await on_web(app, "/squad remove site a")
        await settled(app)
        notices = [body for label, body in await bodies(app, LEAD) if label == SYSTEM]
        assert any("unassigned from #1" in body for body in notices)
        await turn(app, LEAD, "list")
        assert "(a)" not in (await results(app, LEAD))[-1]


async def test_deleting_a_member_session_unassigns_it_and_tells_the_leader(
    tmp_path: Path, sock_path: Path
) -> None:
    provider = provider_for(
        {
            LEAD: [
                tool("create", name="draft", assignees=[A]),
                text_turn("ok"),
                text_turn("noted"),
                text_turn("spare"),
                tool("list"),
                text_turn("listed"),
            ],
            A: [text_turn("working")],
        }
    )
    async with squad_of_three(tmp_path, sock_path, provider) as app:
        await turn(app, LEAD)
        # The web route's delete, which is what /delete calls for a session.
        assert await app.dispatcher._manager.delete(A)
        await settled(app)
        notices = [body for label, body in await bodies(app, LEAD) if label == SYSTEM]
        assert any("unassigned from #1" in body for body in notices)
        await turn(app, LEAD, "list")
        assert "(a)" not in (await results(app, LEAD))[-1]
