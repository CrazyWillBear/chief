"""The owner's own threads are guarded from boot; Main stays so."""

from pathlib import Path

import pytest
from sqlalchemy import update

from chief.persistence.models import SessionRow
from tests.boot.test_app import boot, make_config, shutdown
from tests.fakes import FakeProvider, text_turn
from tests.peers.test_peers import OWNER_HANDLE, STRANGER, owner, running
from tests.squads.test_squad_daemon import on_web


async def test_the_owners_imessage_thread_and_main_start_guarded(
    tmp_path: Path, sock_path: Path
) -> None:
    provider = FakeProvider([text_turn("hi")])
    async with running(tmp_path, sock_path, provider, imessage_enabled=True) as (
        app,
        _,
        _web,
    ):
        for thread in ("web:main", OWNER_HANDLE):
            assert await app.store.shielded(thread)
        assert not await app.store.shielded(STRANGER)
        # An ordinary chat's first message makes an ordinary session.
        await app.dispatcher.handle(owner("web", "web:chat", "hello"))
        assert not await app.store.shielded("web:chat")


async def test_main_is_there_and_protected_from_the_first_start(
    tmp_path: Path, sock_path: Path
) -> None:
    provider = FakeProvider([])
    async with running(tmp_path, sock_path, provider, imessage_enabled=True) as (
        app,
        _,
        _web,
    ):
        assert await app.store.channel("web:main") == "web"
        assert await app.store.shielded("web:main")
        assert await app.store.verified("web:main")


@pytest.mark.parametrize("left", [None, False])
async def test_a_restart_gives_main_its_protection_back(
    tmp_path: Path, sock_path: Path, left: bool | None
) -> None:
    config = make_config(tmp_path, sock_path)
    app, streams = await boot(config, FakeProvider([]))
    try:
        async with app.store._factory() as db:  # as an older release left it
            await db.execute(update(SessionRow).values(shielded=left, verified=left))
            await db.commit()
    finally:
        await shutdown(app, streams)

    app, streams = await boot(config, FakeProvider([]))
    try:
        assert await app.store.shielded("web:main")
        assert await app.store.verified("web:main")
        for verb in ("unverify", "unguard"):
            reply = await on_web(app, f"/session {verb} main", "web:main")
            assert reply == "error: Main is always guarded and verified"
        assert await app.store.shielded("web:main")
    finally:
        await shutdown(app, streams)
