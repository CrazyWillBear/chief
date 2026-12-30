"""tell_on_stop in the real daemon: a send_msg call saves the ask; its stop answers it.

Only the model and the device transports are fakes.
"""

import asyncio
from pathlib import Path

from sqlalchemy import select

from chief.adapters.base import SYSTEM, Message
from chief.persistence.db import make_session_factory
from chief.persistence.models import PeerMessageRow
from tests.fakes import FakeProvider, text_turn, tool_turn
from tests.peers.test_peers import called
from tests.squads.test_board_daemon import (
    IS,
    A,
    B,
    bodies,
    settled,
    squad_of_three,
)


async def test_an_ask_from_a_send_msg_call_is_saved_and_answered_when_its_target_stops(
    tmp_path: Path, sock_path: Path
) -> None:
    hold = asyncio.Event()
    provider = FakeProvider([])
    provider.route(
        IS[A],
        [
            tool_turn("send_msg", {"to": B, "text": "status?", "tell_on_stop": True}),
            text_turn("asked"),
            text_turn("noted"),
        ],
    )
    provider.route(IS[B], [text_turn("done"), text_turn("spare")], hold=hold)
    async with squad_of_three(tmp_path, sock_path, provider) as app:
        await app.dispatcher.handle(Message("web", SYSTEM, A, "go"))
        # B is parked before it stops: the ask is still pending in the saved row.
        await called(provider, "status?")
        async with make_session_factory(app.engine)() as db:
            [row] = await db.scalars(
                select(PeerMessageRow).where(
                    PeerMessageRow.sender == A, PeerMessageRow.recipient == B
                )
            )
        assert row.tell_on_stop is True
        hold.set()
        await settled(app)
        assert any("stopped: finished" in body for _, body in await bodies(app, A))
