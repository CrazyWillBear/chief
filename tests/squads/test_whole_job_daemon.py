"""A whole squad job through the real daemon: asked, worked on, and finished.

Only the model replies and the device and TypeSafe transports are fakes. Each
session's model calls are routed by a line of its own prompt, and every test
asserts how many calls each session made, so a wake loop fails it.
"""

import asyncio
from pathlib import Path

import pytest

from chief.adapters.base import SYSTEM, Message
from chief.persistence.squads import SquadStore
from chief.provider.base import ProviderEvent
from tests.boot.test_auto_mode_checks import Cockpit, judged, write
from tests.fakes import FakeProvider, text_turn, tool_turn
from tests.peers.test_peers import (
    Ticks,
    called,
    killed,
    mail_in,
    owner,
    rebooted,
    running,
)
from tests.squads.test_board_daemon import settled
from tests.squads.test_notices_daemon import notices
from tests.squads.test_squad_cards import results
from tests.squads.test_squad_daemon import calls_with, on_web, squad_of_two, state
from tests.squads.test_squad_tool import answer, next_card, until
from tests.squads.test_tasks_daemon import reminders, tool

LEAD, A = "web:lead", "web:a"
IS_LEAD, IS_A = "Your role: leader", "Your role: member"


def from_chief(thread: str, text: str) -> Message:
    return Message("web", SYSTEM, thread, text)


async def stalled_job(
    tmp_path: Path, sock_path: Path, *, stop: bool
) -> tuple[list[str], int, FakeProvider]:
    """Leader assigns a task to a member, which is held mid-call; then optionally stops.

    Returns the notices sent to the leader, its stall reminders, and the provider.
    """
    hold = asyncio.Event()
    provider = FakeProvider([])
    provider.route(
        IS_LEAD,
        [
            tool("create", name="draft", assignees=[A]),
            text_turn("assigned"),
            text_turn("waiting"),  # the stop acknowledgement, or the stall reminder
            text_turn("the member finished"),  # its finish notice, unstopped only
        ],
    )
    provider.route(
        IS_A,
        [tool_turn("read_file", {"path": "README.md"}), text_turn("done")],
        hold=hold,
    )
    async with squad_of_two(tmp_path, sock_path, provider) as app:
        ticks = Ticks(app)
        await app.dispatcher.handle(from_chief(LEAD, "go"))
        await called(provider, IS_A)
        if stop:
            await on_web(app, "/squad stop site")
        hold.set()
        await ticks.wait(A)
        await settled(app)
        return await notices(app), await reminders(app), provider


async def test_a_stopped_squad_sends_no_idle_notice_or_stall_reminder(
    tmp_path: Path, sock_path: Path
) -> None:
    sent, reminded, provider = await stalled_job(tmp_path, sock_path, stop=True)
    assert sent == []
    assert reminded == 0
    assert len(calls_with(provider, IS_A)) == 1
    assert len(calls_with(provider, IS_LEAD)) == 3


async def test_the_same_job_unstopped_is_noticed_and_reminded(
    tmp_path: Path, sock_path: Path
) -> None:
    sent, reminded, provider = await stalled_job(tmp_path, sock_path, stop=False)
    assert sent != []
    assert reminded != 0
    assert len(calls_with(provider, IS_A)) == 2
    assert len(calls_with(provider, IS_LEAD)) == 4


MAIN, SITE_LEAD = "web:main", "web:site-lead"
RESEARCHER, WRITER = "web:researcher", "web:writer"
MAIN_ASK = "MAIN-GO build a small site with a researcher and a writer"
RESEARCH_GO, WRITE_GO = "RESEARCH-GO write the notes", "WRITE-GO publish them"


def finish(result: str) -> list[ProviderEvent]:
    return tool_turn("finish", {"result": result})


async def test_a_message_only_job_runs_through_a_proxy_across_a_restart(
    tmp_path: Path, sock_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    parked = asyncio.Event()  # the writer's first call waits here until the daemon dies
    first = FakeProvider([])
    box = Cockpit(tmp_path, first)
    box.scores = {"leak": 0.9}
    settings = {**judged(tmp_path, monkeypatch, box), "gate_approved": ()}
    first.route(
        IS_LEAD,
        [
            tool_turn(
                "squad",
                {
                    "action": "add",
                    "name": "site",
                    "session": "researcher",
                    "message": RESEARCH_GO,
                    "model": "v/one",
                },
            ),
            tool_turn(
                "squad",
                {
                    "action": "add",
                    "name": "site",
                    "session": "writer",
                    "message": WRITE_GO,
                    "model": "v/two",
                    "temporary": True,
                },
            ),
            text_turn("recruited"),
            tool_turn(
                "squad",
                {
                    "action": "escalate",
                    "id": 1,
                    "note": "the owner should see the write",
                },
            ),
            text_turn("asked the owner"),
            text_turn("the researcher finished its notes"),
        ],
    )
    first.route(
        MAIN_ASK,
        [
            tool_turn(
                "squad",
                {"action": "create", "name": "site", "message": "LEAD-GO build it"},
            ),
            text_turn("started"),
        ],
    )
    first.route(
        RESEARCH_GO,
        [write(box.target), text_turn("carrying on"), text_turn("notes saved")],
    )
    first.route(WRITE_GO, [finish("notes published")], hold=parked)
    async with running(tmp_path, sock_path, first, **settings) as (app, _, _web):
        ticks = Ticks(app)
        await on_web(app, "/auto-mode-this-session on", MAIN)
        await app.dispatcher.handle(owner("web", MAIN, MAIN_ASK))
        await ticks.wait(SITE_LEAD, 2)
        assert len(box.asked) == 1
        assert await next_card(app, MAIN) == 1
        answer(app, MAIN, "yes 1")
        await ticks.wait(RESEARCHER, 2)
        assert app.peers is not None
        await until(lambda: len(app.peers.router._tasks) == 1)
        # Researcher: write, carry on, notes. Writer: its parked first call only.
        assert first.models.count("v/one") == 3
        assert first.models.count("v/two") == 1
        assert len(calls_with(first, MAIN_ASK)) == 2
        assert len(calls_with(first, IS_LEAD)) == 6
        assert box.target.read_text() == "x"
        assert any(
            r.startswith("approved #1: write_file")
            for r in await results(app, RESEARCHER)
        )
        left = killed(tmp_path, "dead")
        await app.peers.router.aclose()

    second = FakeProvider([])
    second.route(MAIN_ASK, [text_turn("the writer finished")])
    second.route(
        IS_LEAD,
        [
            tool_turn(
                "send_msg", {"to": MAIN, "text": "the writer finished the notes"}
            ),
            text_turn("told the owner"),
        ],
    )
    second.route(WRITE_GO, [finish("notes published")])
    async with rebooted(left, sock_path, second, **settings) as app:
        assert second.models.count("v/two") == 1  # resumed, then finished
        assert len(calls_with(second, MAIN_ASK)) == 1
        assert len(calls_with(second, IS_LEAD)) == 2
        assert await state(app) == {"site": (SITE_LEAD, [RESEARCHER])}
        store = SquadStore(app.store._factory)
        [squad] = await store.all()
        assert await store.tasks.all(squad.id) == []
        assert [f.thread_key for f in await store.finished.all()] == [WRITER]
        assert any(
            "the writer finished the notes" in str(m["content"])
            for m in await mail_in(app, MAIN)
        )
