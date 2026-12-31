"""``chat_setup`` on the real daemon: the owner's yes, a text, and the answer to it.

Messages.app (its database and its sends) and the model are the only fakes.
"""

import asyncio
import json
from pathlib import Path

import pytest

from chief.adapters.imessage_store import open_ro
from chief.bus import Event
from tests.adapters.test_imessage import FakeStore
from tests.boot.test_app import web_cockpit
from tests.boot.test_imessage_approvals_boot import fake_messages
from tests.fakes import FakeProvider, disk_settings, text_turn, tool_turn
from tests.peers.test_peers import Ticks, owner
from tests.squads.test_imessage_member_daemon import imessage
from tests.squads.test_squad_daemon import wakes_done
from tests.squads.test_squad_tool import (
    answer,
    next_card,
    open_card,
    results,
    turn,
    until,
)

MAIN = "web:main"
MIA = "+15550003333"
BO = "+15550002222"


def offered(provider: FakeProvider, marker: str) -> set[str]:
    """The tools offered on the model calls whose messages hold ``marker``."""
    return {
        spec.name
        for specs, call in zip(provider.tool_specs, provider.calls, strict=True)
        if marker in json.dumps(call)
        for spec in specs
    }


def _texts_to(store: FakeStore, handle: str) -> list[str]:
    """Every text chief sent to one chat."""
    query = (
        "SELECT message.text FROM message "
        "JOIN chat_message_join ON message_id = message.ROWID "
        "JOIN chat ON chat.ROWID = chat_id "
        "WHERE is_from_me = 1 AND chat_identifier = ?"
    )
    with open_ro(store.path) as conn:
        return [text for (text,) in conn.execute(query, (handle,))]


async def test_a_chat_is_set_up_wakes_on_its_person_and_is_stopped(
    tmp_path: Path, sock_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store, sent = fake_messages(tmp_path, monkeypatch)
    provider = FakeProvider([text_turn("CLEAN")])  # the injection screen, once
    start = {"action": "start", "who": "+1 555-000-3333", "name": "Mia"}
    stop = {"action": "stop", "who": "Mia"}
    # Every later turn of a chat holds its first marker too, so the newest leads.
    provider.route("STOP-NOW", [tool_turn("chat_setup", stop), text_turn("ended")])
    provider.route("SET-UP", [tool_turn("chat_setup", start), text_turn("done")])
    provider.route(
        "monitor #1 fired",
        [tool_turn("reply", {"text": "hey Mia"}), text_turn("asked"), text_turn("ok")],
    )
    async with web_cockpit(tmp_path, sock_path, provider, **imessage(store.path)) as (
        app,
        _client,
        _frames,
    ):
        going = turn(app, MAIN, "SET-UP a chat with Mia")
        card = await next_card(app, MAIN)
        question = open_card(app, MAIN, card).question
        assert '"Mia" ("+15550003333")' in question and "tools: texting" in question
        assert await app.store.channel(MIA) is None
        answer(app, MAIN, f"yes {card}")
        await going
        [said] = await results(app, MAIN)
        assert said.startswith("ok:")
        assert disk_settings(MIA)["tools"] == {"set": ["texting"]}
        assert "chat_setup" in offered(provider, "SET-UP")

        ticks = Ticks(app)
        store.add_message(BO, "hello?", chat=BO)
        store.add_message(MIA, "dinner?", chat=MIA)
        reply_card = await next_card(app, MIA, after=card)
        await ticks.wait(MIA)
        # As every send to someone else, the first reply is the owner's to allow.
        answer(app, MIA, f"yes {reply_card}")
        await until(lambda: "hey Mia" in sent)
        await wakes_done(app)
        assert _texts_to(store, MIA) == ["hey Mia"]
        assert await app.store.channel(BO) is None
        assert "chat_setup" not in offered(provider, "monitor #1 fired")

        await app.dispatcher.handle(owner("web", MAIN, "STOP-NOW please"))
        assert "stopped watching Mia" in (await results(app, MAIN))[-1]
        calls, heard = len(provider.calls), asyncio.Event()

        async def hears(event: Event) -> None:
            if event.payload.get("text") == "still there?":
                heard.set()  # after the monitors, which subscribed first

        app.bus.subscribe(hears)
        store.add_message(MIA, "still there?", chat=MIA)
        await asyncio.wait_for(heard.wait(), 5)
        assert len(provider.calls) == calls
        assert await app.store.channel(MIA) == "imessage"
