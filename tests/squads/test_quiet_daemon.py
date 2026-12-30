"""Quiet notices through the real daemon: a real session, a real quiet tick.

Only the model and the device transports are fakes. The quiet check's clock is
the test's: it runs on real time plus an offset the test moves, so a session's own
stamps (made on real time) are read as they were. The check itself is the real
``QuietNotices.tick``, run on the boot's own instance.
"""

import asyncio
import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import select

from chief.adapters.base import SYSTEM, Message
from chief.boot.app import App
from chief.peers.envelope import PeerMessage
from chief.persistence.db import make_session_factory
from chief.persistence.models import PeerMessageRow
from chief.persistence.squads import SquadStore
from tests.fakes import FakeProvider, text_turn, tool_turn
from tests.peers.test_peers import called, owner
from tests.squads.test_board_daemon import (
    IS,
    LEAD,
    A,
    B,
    bodies,
    provider_for,
    settled,
    squad_of_three,
)
from tests.squads.test_squad_daemon import on_web
from tests.squads.test_tasks_daemon import assign, stops_with_an_open_task, tool

PROXY = "web:proxy"
MINUTE = 60
QUIET = "has been quiet for"
GATE = ("send_msg", "read_file", "spawn_agent", "shell")


class Clock:
    """The boot's quiet check, on a clock the test moves forward."""

    def __init__(self, app: App) -> None:
        assert app.quiet is not None
        self._quiet = app.quiet
        self._offset = 0.0
        self._quiet._clock = lambda: time.time() + self._offset

    async def later(self, minutes: float) -> None:
        """Move the clock on, and run one quiet check at its new time."""
        self._offset += minutes * MINUTE
        await self._quiet.tick()


async def quiet_notices(app: App, thread: str) -> list[str]:
    """The quiet notices a thread has been sent, read from the mail itself."""
    async with make_session_factory(app.engine)() as db:
        rows = await db.scalars(
            select(PeerMessageRow).where(PeerMessageRow.recipient == thread)
        )
        return [row.text for row in rows if QUIET in row.text]


async def running_tool(app: App, thread: str, name: str) -> None:
    """Wait until a thread's turn is inside the tool ``name``."""

    async def until() -> None:
        # The session the daemon runs, found as the quiet check finds it.
        while (session := app.cleanup._manager.peek(thread)) is None or (
            session.current_tool != name
        ):
            await asyncio.sleep(0.01)

    await asyncio.wait_for(until(), timeout=5)


@asynccontextmanager
async def quiet_squad(
    tmp_path: Path, sock_path: Path, provider: FakeProvider, **overrides: Any
) -> AsyncIterator[tuple[App, Clock]]:
    """Squad ``site`` (web:lead over web:a and web:b), on the test's clock."""
    async with squad_of_three(tmp_path, sock_path, provider, **overrides) as app:
        yield app, Clock(app)


async def test_a_member_hung_on_the_model_is_reported_once(
    tmp_path: Path, sock_path: Path
) -> None:
    hold = asyncio.Event()
    provider = provider_for({LEAD: [text_turn("noted"), text_turn("again")]})
    provider.route(IS[A], [text_turn("done")], hold=hold)
    async with quiet_squad(tmp_path, sock_path, provider) as (app, clock):
        turn = asyncio.create_task(
            app.dispatcher.handle(Message("web", SYSTEM, A, "HANG-MODEL"))
        )
        await called(provider, "HANG-MODEL")
        await clock.later(11)
        [notice] = await quiet_notices(app, LEAD)
        assert "waiting on the model" in notice
        await clock.later(1)
        assert len(await quiet_notices(app, LEAD)) == 1
        hold.set()
        await turn


async def test_a_member_hung_on_a_tool_call_is_reported(
    tmp_path: Path, sock_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    provider = provider_for(
        {
            LEAD: [text_turn("noted")],
            A: [tool_turn("shell", {"command": "sleep 600", "timeout": 900})],
        }
    )
    overrides = {"gate_approved": GATE, "typesafe_screen_tools": ()}
    async with quiet_squad(tmp_path, sock_path, provider, **overrides) as (app, clock):
        turn = asyncio.create_task(
            app.dispatcher.handle(Message("web", SYSTEM, A, "go"))
        )
        await running_tool(app, A, "shell")
        await clock.later(11)
        [notice] = await quiet_notices(app, LEAD)
        assert "running shell" in notice
        turn.cancel()


async def test_a_member_woken_by_another_member_and_hung_is_reported(
    tmp_path: Path, sock_path: Path
) -> None:
    hold = asyncio.Event()
    provider = provider_for(
        {
            LEAD: [text_turn("noted")],
            B: [tool_turn("send_msg", {"to": A, "text": "HANG-A"}), text_turn("sent")],
        }
    )
    provider.route(IS[A], [text_turn("done")], hold=hold)
    async with quiet_squad(tmp_path, sock_path, provider) as (app, clock):
        # Not turn(): settling would wait on the wake that hangs.
        await app.dispatcher.handle(Message("web", SYSTEM, B, "go"))
        await called(provider, "HANG-A")
        await clock.later(11)
        [notice] = [n for n in await quiet_notices(app, LEAD) if A in n]
        assert "waiting on the model" in notice
        hold.set()


async def test_a_finished_task_is_not_reported_as_quiet(
    tmp_path: Path, sock_path: Path
) -> None:
    provider = stops_with_an_open_task(
        text_turn("noted"),
        text_turn("spare"),
        member=[
            tool("update", number=1, status="done", note="drafted"),
            text_turn("all done"),
        ],
    )
    async with quiet_squad(tmp_path, sock_path, provider) as (app, clock):
        await assign(app)
        await settled(app)
        await clock.later(11)
        assert await quiet_notices(app, LEAD) == []


async def test_an_owners_job_is_not_reported_while_running_or_after_it_finishes(
    tmp_path: Path, sock_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    hold = asyncio.Event()
    provider = provider_for({LEAD: [text_turn("noted"), text_turn("spare")]})
    provider.route(IS[A], [text_turn("waited"), text_turn("finished")], hold=hold)
    async with quiet_squad(tmp_path, sock_path, provider) as (app, clock):
        job = asyncio.create_task(app.dispatcher.handle(owner("web", A, "do it")))
        await called(provider, "do it")
        await clock.later(11)
        assert await quiet_notices(app, LEAD) == []
        hold.set()
        await job
        await clock.later(11)
        assert await quiet_notices(app, LEAD) == []
        # After a restart the same turn is read from the transcript.
        monkeypatch.setattr(app.cleanup._manager, "peek", lambda thread: None)
        await clock.later(11)
        assert await quiet_notices(app, LEAD) == []


async def test_a_leaders_mention_after_an_owners_job_is_reported_when_hung(
    tmp_path: Path, sock_path: Path
) -> None:
    hold = asyncio.Event()
    provider = FakeProvider([])
    provider.route(
        IS[LEAD],
        [
            tool_turn("send_msg", {"to": A, "text": "HANG-A"}),
            text_turn("sent"),
            text_turn("heard"),
            text_turn("noticed"),
        ],
    )
    provider.route(
        "HANG-A", [text_turn("done"), text_turn("again"), text_turn("more")], hold=hold
    )
    provider.route(IS[A], [text_turn("finished")])
    async with quiet_squad(tmp_path, sock_path, provider) as (app, clock):
        await app.dispatcher.handle(owner("web", A, "do it"))
        await app.dispatcher.handle(Message("web", SYSTEM, LEAD, "go"))
        await called(provider, "HANG-A")
        await clock.later(11)
        [notice] = [n for n in await quiet_notices(app, LEAD) if A in n]
        assert "waiting on the model" in notice
        hold.set()


async def test_a_note_read_into_an_owners_turn_leaves_it_the_owners(
    tmp_path: Path, sock_path: Path
) -> None:
    hold = asyncio.Event()
    provider = FakeProvider([])
    provider.route(IS[A], [text_turn("done")], hold=hold)
    async with quiet_squad(tmp_path, sock_path, provider) as (app, clock):
        assert app.peers is not None
        await app.peers.router.leave_note(PeerMessage("n1", "web:z", A, "a note"))
        job = asyncio.create_task(app.dispatcher.handle(owner("web", A, "do it")))
        await called(provider, "do it")
        await clock.later(11)
        assert await quiet_notices(app, LEAD) == []
        hold.set()
        await job


async def test_an_owners_group_post_answered_by_its_reader_is_not_reported_quiet(
    tmp_path: Path, sock_path: Path
) -> None:
    provider = FakeProvider([])
    provider.route(IS[A], [tool_turn("group_chat", {"text": "done"}), text_turn("ok")])
    async with quiet_squad(tmp_path, sock_path, provider) as (app, clock):
        await on_web(app, "/squad post site @a do it")
        await settled(app)
        await clock.later(11)
        assert await quiet_notices(app, LEAD) == []


async def test_a_stop_is_reported_once_and_no_quiet_notice_follows(
    tmp_path: Path, sock_path: Path
) -> None:
    provider = stops_with_an_open_task(
        text_turn("noted"), text_turn("spare"), member=[text_turn("done")]
    )
    async with quiet_squad(tmp_path, sock_path, provider) as (app, clock):
        await assign(app)
        await settled(app)
        await clock.later(11)
        assert await quiet_notices(app, LEAD) == []
        stops = [body for _, body in await bodies(app, LEAD) if "stopped:" in body]
        assert len(stops) == 1


async def test_an_owners_job_parked_on_an_approval_is_not_reported_after_it_finishes(
    tmp_path: Path, sock_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    notes = tmp_path / "notes.txt"
    notes.write_text("the notes")
    provider = provider_for(
        {
            A: [
                tool_turn("read_file", {"path": str(notes)}),
                text_turn("finished"),
                text_turn("spare"),
            ]
        }
    )
    overrides = {"gate_always_ask": ("read_file",)}
    async with quiet_squad(tmp_path, sock_path, provider, **overrides) as (app, clock):
        broker = app.dispatcher._approvals
        assert broker is not None
        job = asyncio.create_task(app.dispatcher.handle(owner("web", A, "do it")))
        async with asyncio.timeout(5):
            while not (cards := broker.open_cards()):
                await asyncio.sleep(0.02)
        [card] = cards
        await clock.later(11)
        assert broker.resolve(card.shown_in, f"yes {card.id}")
        await job
        await clock.later(11)
        assert await quiet_notices(app, LEAD) == []
        monkeypatch.setattr(app.cleanup._manager, "peek", lambda thread: None)
        await clock.later(11)
        assert await quiet_notices(app, LEAD) == []


async def wait_for_body(app: App, thread: str, text: str, count: int = 1) -> None:
    """Wait until ``count`` posts or mail in a thread contain ``text``."""

    async def until() -> None:
        while sum(text in body for _, body in await bodies(app, thread)) < count:
            await asyncio.sleep(0.02)

    await asyncio.wait_for(until(), timeout=5)


async def leader_done_with_report(provider: FakeProvider, app: App) -> None:
    """Wait until the leader has been called with a member's report and stopped."""

    def heard() -> bool:
        return any(
            "REPORT-7" in str(call) and IS[LEAD] in str(call) for call in provider.calls
        )

    async def until() -> None:
        while not heard():
            await asyncio.sleep(0.02)
        while (session := app.cleanup._manager.peek(LEAD)) is not None and session.busy:
            await asyncio.sleep(0.02)

    await asyncio.wait_for(until(), timeout=5)


async def test_a_proxys_job_reported_mid_turn_is_finished_once_and_stays_quiet(
    tmp_path: Path, sock_path: Path
) -> None:
    hold_a = asyncio.Event()
    hold_report = asyncio.Event()
    provider = FakeProvider([])
    provider.route(
        IS[LEAD],
        [
            tool_turn("send_msg", {"to": A, "text": "A-JOB-7"}),
            text_turn("handed off"),
            text_turn("finished"),
            text_turn("noticed"),
            text_turn("noticed"),
        ],
    )
    provider.route(
        "GIVE-JOB",
        [tool_turn("send_msg", {"to": LEAD, "text": "WORK-7"}), *[text_turn("ok")] * 3],
    )
    # Ordered before A's first route: A's second call also carries A-JOB-7.
    provider.route("REPORT-7", [text_turn("A finished")], hold=hold_report)
    provider.route(
        "A-JOB-7",
        [tool_turn("send_msg", {"to": LEAD, "text": "REPORT-7"})],
        hold=hold_a,
    )
    async with quiet_squad(tmp_path, sock_path, provider) as (app, clock):
        await SquadStore(app.store._factory).set_proxy(LEAD, PROXY)
        await app.store.ensure_session(PROXY, "web")
        await app.dispatcher.handle(owner("web", PROXY, "GIVE-JOB"))
        # A is parked mid-turn, so the leader's first stop finds it working.
        await called(provider, "A-JOB-7")
        await wait_for_body(app, PROXY, "stopped: members still working")
        hold_a.set()
        await called(provider, "REPORT-7")
        # The leader hears the report and finishes while A is still parked.
        await leader_done_with_report(provider, app)
        hold_report.set()
        await settled(app)
        finished = [b for _, b in await bodies(app, PROXY) if "stopped: finished" in b]
        assert len(finished) == 1
        await clock.later(11)
        assert await quiet_notices(app, PROXY) == []
