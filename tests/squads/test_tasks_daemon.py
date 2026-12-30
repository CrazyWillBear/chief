"""The task board through the real daemon: wakes, a restart, the prompt, the stall.

Like ``test_board_daemon``, only the model and the device transports are fakes.
"""

import asyncio
import json
from pathlib import Path
from typing import Any

import pytest

from chief.adapters.base import SYSTEM, Message
from chief.boot.app import App
from chief.peers.envelope import PeerMessage
from chief.provider.base import ProviderEvent, ToolCall
from chief.squads.notices import StopNotices
from chief.tools.registry import ToolRegistry
from tests.boot.test_auto_mode_checks import write
from tests.fakes import FakeProvider, text_turn, tool_turn
from tests.peers.test_peers import Ticks, called, killed, rebooted
from tests.squads.test_board_daemon import (
    IS,
    LEAD,
    A,
    B,
    Script,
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
                tool("update", number=1, status="done", note="drafted"),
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


async def test_a_completion_note_wakes_the_leader_once(
    tmp_path: Path, sock_path: Path
) -> None:
    provider = stops_with_an_open_task(
        text_turn("noted"),
        text_turn("spare"),
        member=[
            tool("update", number=1, note="halfway"),
            tool("update", number=1, status="done", note="drafted"),
            text_turn("all done"),
        ],
    )
    async with squad_of_three(tmp_path, sock_path, provider) as app:
        await assign(app)
        await settled(app)
        [(sender, report)] = await bodies(app, LEAD)
        assert sender == "peer" and "Result: drafted" in report
        assert runs(provider, LEAD) == 3  # its own turn's two calls, then the report


async def test_a_member_that_only_left_a_note_still_gets_one_stop_notice(
    tmp_path: Path, sock_path: Path
) -> None:
    provider = stops_with_an_open_task(
        text_turn("noted"),
        text_turn("reminded"),
        text_turn("spare"),
        member=[tool("update", number=1, note="halfway"), text_turn("pausing")],
    )
    async with squad_of_three(tmp_path, sock_path, provider) as app:
        await assign(app)
        await settled(app)
        assert kinds(await bodies(app, LEAD)) == [
            "Member web:a stopped: finished",
            "reminder",
        ]
        assert runs(provider, LEAD) == 4  # one turn on the stop, one on the reminder


async def test_a_temporary_members_finish_is_the_only_wake_for_its_task(
    tmp_path: Path, sock_path: Path
) -> None:
    job = "web:job"
    provider = FakeProvider([])
    provider.route(
        "You are temporary",
        [
            tool("update", number=1, status="done", note="42 files"),
            tool_turn("finish", {"result": "42 files"}),
        ],
    )
    add = {"action": "add", "session": "job", "message": "count", "temporary": True}
    provider.route(
        IS[LEAD],
        [
            tool_turn("squad", add),
            tool("create", name="count", assignees=["job"]),
            *[text_turn("ok") for _ in range(3)],
        ],
    )
    async with squad_of_three(tmp_path, sock_path, provider) as app:
        app.dispatcher.hold([job])  # until the leader has made its task
        await app.dispatcher.handle(Message("web", SYSTEM, LEAD, "go"))
        app.dispatcher.release(job)
        await settled(app)
        [go] = [body for _, body in await bodies(app, job) if "Task #1" in body]
        assert "call finish with the result" in go
        assert "If you have other open tasks" in go
        assert "call finish with the result" in (await results(app, job))[0]
        [(sender, report)] = await bodies(app, LEAD)
        assert sender == "peer"
        assert "#1 is now done." in report and "42 files" in report
        assert runs(provider, LEAD) == 4  # its own turn's three calls, then the report


async def test_a_temporary_member_closes_one_of_its_tasks_and_finishes_the_last(
    tmp_path: Path, sock_path: Path
) -> None:
    job = "web:job"
    provider = FakeProvider([])
    provider.route(
        "You are temporary",
        [
            tool("update", number=1, status="done", note="42 files"),
            tool_turn("finish", {"result": "all named well"}),
        ],
    )
    add = {"action": "add", "session": "job", "message": "count", "temporary": True}
    provider.route(
        IS[LEAD],
        [
            tool_turn("squad", add),
            tool("create", name="count", assignees=["job"]),
            tool("create", name="check", assignees=["job"], depends_on=[1]),
            *[text_turn("ok") for _ in range(4)],
        ],
    )
    async with squad_of_three(tmp_path, sock_path, provider) as app:
        app.dispatcher.hold([job])  # until the leader has made both tasks
        await app.dispatcher.handle(Message("web", SYSTEM, LEAD, "go"))
        app.dispatcher.release(job)
        await settled(app)
        [first, second] = [b for _, b in await bodies(app, job) if "is ready for" in b]
        assert "Task #1" in first and "number=1, status=done" in first
        assert "Task #2" in second  # still open, as the first was not closed by finish
        done = [body for _, body in await bodies(app, LEAD) if "is now done." in body]
        assert ["#1 is now done." in body for body in done] == [True, False]
        assert "42 files" in done[0] and "all named well" in done[1]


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


def stops_with_an_open_task(
    *leader: list[ProviderEvent], member: Script | None = None
) -> FakeProvider:
    """The leader gives A a task that A leaves open; ``leader`` is what it does next."""
    return provider_for(
        {
            LEAD: [
                tool("create", name="draft", assignees=[A]),
                text_turn("assigned"),
                *leader,
            ],
            A: member or [text_turn("working")],
        }
    )


async def assign(app: App) -> None:
    """Run the leader's turn to its end, and only then the turns it sets off."""
    app.dispatcher.hold([A, B])
    await app.dispatcher.handle(Message("web", SYSTEM, LEAD, "go"))
    app.dispatcher.release(A)
    app.dispatcher.release(B)


def kinds(mail: list[tuple[str, str]]) -> list[str]:
    """What each message to the leader is: a member's stop, or the reminder."""
    return ["reminder" if STALL in body else body.split(".")[0] for _, body in mail]


async def test_a_stop_wakes_the_leader_once_and_the_reminder_waits_for_its_turn(
    tmp_path: Path, sock_path: Path
) -> None:
    provider = stops_with_an_open_task(text_turn("noted"), text_turn("reminded"))
    async with squad_of_three(tmp_path, sock_path, provider) as app:
        await assign(app)
        await settled(app)
        assert kinds(await bodies(app, LEAD)) == [
            "Member web:a stopped: finished",
            "reminder",
        ]
        assert runs(provider, LEAD) == 4  # one turn on the stop, one on the reminder


async def test_a_leader_that_acts_on_a_stop_notice_is_not_reminded(
    tmp_path: Path, sock_path: Path
) -> None:
    provider = stops_with_an_open_task(
        tool("update", number=1, status="cancelled"), text_turn("closed it")
    )
    async with squad_of_three(tmp_path, sock_path, provider) as app:
        await assign(app)
        await settled(app)
        assert kinds(await bodies(app, LEAD)) == ["Member web:a stopped: finished"]


async def test_a_member_turn_that_owes_no_notice_still_leads_to_a_reminder(
    tmp_path: Path, sock_path: Path
) -> None:
    hold = asyncio.Event()
    provider = provider_for(
        {
            LEAD: [
                tool("create", name="draft"),
                text_turn("made it"),
                text_turn("reminded"),
            ]
        }
    )
    provider.route(IS[A], [text_turn("done")], hold=hold)
    async with squad_of_three(tmp_path, sock_path, provider) as app:
        member = asyncio.create_task(turn(app, A))
        await called(provider, IS[A])
        await turn(app, LEAD)
        assert await bodies(app, LEAD) == []
        hold.set()
        await member
        assert kinds(await bodies(app, LEAD)) == ["reminder"]


async def test_a_failed_stop_notice_does_not_skip_the_stall_check(
    tmp_path: Path, sock_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def fail(*_: object) -> None:
        raise RuntimeError("disk full")

    monkeypatch.setattr(StopNotices, "stopped", fail)
    provider = stops_with_an_open_task(text_turn("reminded"))
    async with squad_of_three(tmp_path, sock_path, provider) as app:
        await assign(app)
        await settled(app)
        assert kinds(await bodies(app, LEAD)) == ["reminder"]


async def test_the_reminder_waits_for_a_stop_notice_still_being_sent(
    tmp_path: Path, sock_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    provider = provider_for(
        {
            LEAD: [
                tool("create", name="draft", assignees=[A, B]),
                text_turn("assigned"),
                *[text_turn("noted") for _ in range(3)],
            ],
            A: [text_turn("working")],
            B: [text_turn("working")],
        }
    )
    async with squad_of_three(tmp_path, sock_path, provider) as app:
        assert app.peers is not None
        deliver = app.peers.router.deliver
        sending, release = asyncio.Event(), asyncio.Event()

        async def slow(message: PeerMessage, *rest: Any) -> None:
            if message.sender == A:
                sending.set()
                await release.wait()
            await deliver(message, *rest)

        monkeypatch.setattr(app.peers.router, "deliver", slow)
        ticks = Ticks(app)
        await assign(app)
        await asyncio.wait_for(sending.wait(), 5)
        await ticks.wait(LEAD, 2)  # its own turn, then the one on B's notice
        assert kinds(await bodies(app, LEAD)) == ["Member web:b stopped: finished"]
        assert await app.store.unread_mail(LEAD) == []

        release.set()
        await settled(app)
        assert kinds(await bodies(app, LEAD)) == [
            "Member web:b stopped: finished",
            "Member web:a stopped: finished",
            "reminder",
        ]


async def test_a_running_member_or_an_owner_card_holds_the_stall_reminder(
    tmp_path: Path, sock_path: Path
) -> None:
    out = tmp_path / "out.txt"
    provider = provider_for(
        {
            LEAD: [
                tool("create", name="draft", assignees=[A]),
                text_turn("ok"),
                *[text_turn("noted") for _ in range(3)],
            ],
            A: [write(out), text_turn("asked"), text_turn("written")],
        }
    )
    async with squad_of_three(tmp_path, sock_path, provider, gate_approved=()) as app:
        ticks = Ticks(app)
        await app.dispatcher.handle(Message("web", SYSTEM, LEAD, "go"))
        # A's call waits on the owner's answer, shown in its leader's chat.
        card = await next_card(app, LEAD)
        assert await reminders(app) == 0
        answer(app, LEAD, f"yes {card}")
        await ticks.wait(A, 2)  # its turn on the outcome, after the one that asked
        await settled(app)
        assert out.read_text() == "x"
        assert await reminders(app) == 1


async def test_an_approved_call_still_running_holds_the_stall_reminder(
    tmp_path: Path, sock_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    started, release = asyncio.Event(), asyncio.Event()
    dispatch = ToolRegistry.dispatch

    async def slow(self: ToolRegistry, call: ToolCall, *rest: Any) -> str:
        if call.name == "write_file":
            started.set()
            await release.wait()
        return await dispatch(self, call, *rest)

    monkeypatch.setattr(ToolRegistry, "dispatch", slow)
    provider = stops_with_an_open_task(
        *[text_turn("noted") for _ in range(4)],
        member=[
            write(tmp_path / "out.txt"),
            text_turn("asked"),
            text_turn("written"),
        ],
    )
    async with squad_of_three(tmp_path, sock_path, provider, gate_approved=()) as app:
        ticks = Ticks(app)
        await assign(app)
        await ticks.wait(A)
        await settled(app)
        answer(app, LEAD, f"yes {await next_card(app, LEAD)}")
        await asyncio.wait_for(started.wait(), 5)
        await turn(app, LEAD, "look")  # every turn has ended; only the call runs
        waiting = "Member web:a stopped: waiting for approval #1"
        assert kinds(await bodies(app, LEAD)) == [waiting]

        release.set()
        await ticks.wait(A, 2)
        await settled(app)
        assert kinds(await bodies(app, LEAD)) == [
            waiting,
            "Member web:a stopped: finished",
            "reminder",
        ]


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


async def test_promoting_a_member_unassigns_its_task(
    tmp_path: Path, sock_path: Path
) -> None:
    provider = provider_for(
        {
            LEAD: [
                tool("create", name="draft", assignees=[A]),
                *[text_turn("ok") for _ in range(8)],
            ],
            A: [text_turn("working"), text_turn("spare")],
        }
    )
    async with squad_of_three(tmp_path, sock_path, provider) as app:
        await turn(app, LEAD)
        assert "draft (a)" in await on_web(app, "/squad tasks site")
        assert "a now leads" in await on_web(app, "/squad leader site a")
        await settled(app)
        assert await on_web(app, "/squad tasks site") == "#1 [todo] draft"
        notices = [body for label, body in await bodies(app, A) if label == SYSTEM]
        assert "You lead the squad now, so you're unassigned from #1." in notices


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


async def test_a_verified_members_result_is_stored_as_peer(
    tmp_path: Path, sock_path: Path
) -> None:
    provider = stops_with_an_open_task(
        text_turn("noted"),
        member=[
            tool("update", number=1, status="done", note="drafted"),
            text_turn("all done"),
        ],
    )
    async with squad_of_three(tmp_path, sock_path, provider) as app:
        await app.store.set_verified(A, True)
        await assign(app)
        await settled(app)
        [(sender, report)] = await bodies(app, LEAD)
        assert sender == "peer" and "Result: drafted" in report


async def test_a_verified_temporary_members_finish_is_stored_as_peer(
    tmp_path: Path, sock_path: Path
) -> None:
    job = "web:job"
    provider = FakeProvider([])
    provider.route(
        "You are temporary",
        [tool_turn("finish", {"result": "42 files"}), text_turn("bye")],
    )
    add = {"action": "add", "session": "job", "message": "count", "temporary": True}
    provider.route(
        IS[LEAD],
        [
            tool_turn("squad", add),
            tool("create", name="count", assignees=["job"]),
            *[text_turn("ok") for _ in range(3)],
        ],
    )
    async with squad_of_three(tmp_path, sock_path, provider) as app:
        app.dispatcher.hold([job])  # until the leader has made its task
        await app.dispatcher.handle(Message("web", SYSTEM, LEAD, "go"))
        await app.store.set_verified(job, True)  # the session exists only now
        app.dispatcher.release(job)
        await settled(app)
        [(sender, report)] = [
            row for row in await bodies(app, LEAD) if "42 files" in row[1]
        ]
        assert sender == "peer"
