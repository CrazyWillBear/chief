"""The owner's own threads are guarded from boot, unless the owner unguards one."""

from pathlib import Path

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


async def test_a_restart_guards_an_old_main_but_keeps_the_owners_choice(
    tmp_path: Path, sock_path: Path
) -> None:
    config = make_config(tmp_path, sock_path)
    app, streams = await boot(config, FakeProvider([]))
    try:
        async with app.store._factory() as db:  # as an older release left it
            await db.execute(update(SessionRow).values(shielded=None, verified=None))
            await db.commit()
        assert not await app.store.shielded("web:main")
    finally:
        await shutdown(app, streams)

    app, streams = await boot(config, FakeProvider([]))
    try:
        assert await app.store.shielded("web:main")
        # Verified by the upgrade, so it stays guarded until the owner unverifies it.
        reply = await on_web(app, "/session unguard main", "web:main")
        assert reply == "error: a verified session stays guarded"
        assert await on_web(app, "/session unverify main", "web:main") == (
            "session main is not verified"
        )
        assert await on_web(app, "/session unguard main", "web:main") == (
            "session main is not guarded"
        )
    finally:
        await shutdown(app, streams)

    app, streams = await boot(config, FakeProvider([]))
    try:
        assert not await app.store.shielded("web:main")
    finally:
        await shutdown(app, streams)
