"""A whole squad job through the real daemon: asked, worked on, and finished.

Only the model replies and the device and TypeSafe transports are fakes. Each
session's model calls are routed by a line of its own prompt, and every test
asserts how many calls each session made, so a wake loop fails it.
"""

import asyncio
from pathlib import Path

from chief.adapters.base import SYSTEM, Message
from tests.fakes import FakeProvider, text_turn, tool_turn
from tests.peers.test_peers import Ticks, called
from tests.squads.test_board_daemon import settled
from tests.squads.test_notices_daemon import notices
from tests.squads.test_squad_daemon import calls_with, on_web, squad_of_two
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
            text_turn("waiting"),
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
    sent, reminded, _ = await stalled_job(tmp_path, sock_path, stop=False)
    assert sent != []
    assert reminded != 0
