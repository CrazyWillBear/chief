"""The hourly wake limit against a leader that is busy, waiting or replaced.

The member's mail is sent straight through the router, so each test says when it
lands; the leader's turns run in the real daemon.
"""

import asyncio
import json
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import httpx
import pytest

from chief.adapters.base import SYSTEM, Message
from chief.boot.app import App
from chief.peers.envelope import PeerMessage, new_id
from chief.peers.router import PeerRouter
from chief.provider.base import ProviderError, ProviderEvent
from tests.boot.test_app import web_cockpit
from tests.boot.test_imessage_approvals_boot import fake_messages
from tests.fakes import FakeProvider, text_turn, tool_turn
from tests.peers.test_peers import STRANGER
from tests.squads.test_imessage_member_daemon import (
    LEAD,
    LEAD_GO,
    imessage,
    join_stranger,
)
from tests.squads.test_squad_daemon import wakes_done


class ChattyMember(FakeProvider):
    """Plays the leader, and has ``send`` run while each of its calls is in flight."""

    send: Callable[[], Awaitable[None]] | None = None

    async def stream(self, **call: Any) -> AsyncIterator[ProviderEvent]:
        if self.send is not None:
            await self.send()
        async for event in super().stream(**call):
            yield event


@asynccontextmanager
async def led(
    tmp_path: Path,
    sock_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    provider: FakeProvider,
    **conf: Any,
) -> AsyncIterator[tuple[App, PeerRouter, httpx.AsyncClient]]:
    """A squad whose one member's chat has others in it, its leader idle."""
    store, _sent = fake_messages(tmp_path, monkeypatch)
    conf = {**imessage(store.path), **conf}
    async with web_cockpit(tmp_path, sock_path, provider, **conf) as (app, client, _):
        await join_stranger(app, client)
        await wakes_done(app)
        assert app.peers is not None and provider.calls == []
        yield app, app.peers.router, client


async def note(router: PeerRouter, n: int) -> None:
    """Have the member write its leader ``NOTE-n``."""
    text = f"NOTE-{n}"
    await router.deliver(PeerMessage(new_id(), STRANGER, LEAD, text), "web", text)


async def unread(app: App, thread: str = LEAD) -> list[str]:
    return [row.text for row in await app.store.unread_mail(thread)]


def ok(times: int) -> list[Any]:
    return [text_turn("ok") for _ in range(times)]


async def test_a_member_writing_during_a_turn_cannot_keep_it_going(
    tmp_path: Path, sock_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    look = tool_turn("read_file", {"path": "README.md"})
    provider = ChattyMember([text_turn("ok"), look, *ok(20)])
    async with led(
        tmp_path, sock_path, monkeypatch, provider, squads_outside_wakes_per_hour=1
    ) as (app, router, _):

        async def send() -> None:
            await note(router, len(provider.calls) + 1)

        provider.send = send
        await app.dispatcher.handle(Message("web", SYSTEM, LEAD, LEAD_GO))
        await wakes_done(app)
        # NOTE-1 is the hour's one wake and keeps the turn going. NOTE-2 is read after
        # the tool the leader calls anyway; NOTE-3 does not make it answer again.
        assert len(provider.calls) == 3
        assert "NOTE-1" in json.dumps(provider.calls[1])
        assert "NOTE-2" in json.dumps(provider.calls[2])
        assert await unread(app) == ["NOTE-3"]
        assert await router.wake_limit.waiting() == {LEAD: [STRANGER]}


async def test_mail_a_turn_never_reached_wakes_the_leader_uncounted(
    tmp_path: Path, sock_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    provider = ChattyMember([])
    provider._script = [ProviderError("down"), *ok(5)]
    async with led(
        tmp_path, sock_path, monkeypatch, provider, squads_outside_wakes_per_hour=2
    ) as (app, router, _):

        async def send() -> None:
            provider.send = None
            await note(router, 1)

        provider.send = send
        await app.dispatcher.handle(Message("web", SYSTEM, LEAD, LEAD_GO))
        await wakes_done(app)
        assert len(provider.calls) == 2  # the failed turn, then the one NOTE-1 wakes
        assert await unread(app) == []
        for n in (2, 3):
            await note(router, n)
            await wakes_done(app)
        # NOTE-1 counted once, so the hour had room for NOTE-2 but not for NOTE-3.
        assert await unread(app) == ["NOTE-3"]


async def test_mail_for_a_leader_waiting_for_a_slot_counts_as_one_wake(
    tmp_path: Path, sock_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    provider = FakeProvider(ok(10))
    async with led(
        tmp_path,
        sock_path,
        monkeypatch,
        provider,
        squads_outside_wakes_per_hour=2,
        max_concurrent_sessions=1,
    ) as (app, router, _):
        async with router._manager._semaphore:
            for n in range(1, 8):
                await note(router, n)
                await asyncio.sleep(0.01)  # the wake runs up to the wait for a slot
        await wakes_done(app)
        assert len(provider.calls) == 1 and await unread(app) == []
        for n in (8, 9):
            await note(router, n)
            await wakes_done(app)
        assert len(provider.calls) == 2 and await unread(app) == ["NOTE-9"]


async def test_a_wake_that_fails_does_not_let_later_mail_in_uncounted(
    tmp_path: Path, sock_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    provider = FakeProvider(ok(5))
    async with led(
        tmp_path, sock_path, monkeypatch, provider, squads_outside_wakes_per_hour=2
    ) as (app, router, _):
        wake = router._wake

        async def failing(channel: str, thread_key: str) -> None:
            raise OSError("db")

        router._wake = failing
        await note(router, 1)
        with pytest.raises(OSError):
            await wakes_done(app)
        router._wake = wake
        for n in (2, 3):
            await note(router, n)
            await wakes_done(app)
        assert len(provider.calls) == 1 and await unread(app) == ["NOTE-3"]


@pytest.mark.parametrize(
    ("route", "change"),
    [
        ("/squads/remove", {"session": STRANGER}),
        ("/squads/leader", {"session": "web:next", "leaving": True}),
        ("/squads/delete", {}),
    ],
)
async def test_held_mail_is_released_once_its_sender_is_no_longer_limited(
    tmp_path: Path,
    sock_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    route: str,
    change: dict[str, object],
) -> None:
    provider = FakeProvider(ok(10))
    async with led(
        tmp_path, sock_path, monkeypatch, provider, squads_outside_wakes_per_hour=1
    ) as (app, router, client):
        for n in (1, 2):
            await note(router, n)
            await wakes_done(app)
        assert await unread(app) == ["NOTE-2"]
        changed = await client.post(route, json={"squad": "site", **change})
        assert changed.status_code == 200, changed.text
        await router.wake_limit.tick()
        await wakes_done(app)
        assert await unread(app) == []
        assert "NOTE-2" in json.dumps(provider.calls)
