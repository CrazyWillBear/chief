"""Guarding a chat from the sidebar: the ``/shield`` route and what follows."""

from pathlib import Path

import pytest

from tests.boot.test_app import web_cockpit
from tests.fakes import FakeProvider
from tests.squads.test_squad_daemon import on_web
from tests.web.test_web import WebParts, login, web

__all__ = ["web"]  # the fixture, imported for these tests


async def _shield(web: WebParts, thread: str, shielded: object = True) -> int:
    body = {"thread": thread, "shielded": shielded}
    return (await web[0].post("/shield", json=body)).status_code


async def _shielded(web: WebParts) -> set[str]:
    rows = (await web[0].get("/sessions")).json()
    return {row["thread"] for row in rows if row["shielded"]}


async def test_guarding_a_chat_needs_the_owners_login(web: WebParts) -> None:
    store = web[3]
    await store.ensure_session("web:a", "web")
    assert await _shield(web, "web:a") == 401
    assert not await store.shielded("web:a")


async def test_the_sidebar_guards_and_unguards_a_chat(web: WebParts) -> None:
    client, _, _, store, _, _, _ = web
    await login(client)
    await store.ensure_session("web:a", "web")
    await store.ensure_session("+15551234567", "imessage")
    assert await _shield(web, "+15551234567") == 200
    assert await _shielded(web) == {"+15551234567"}
    assert await _shield(web, "+15551234567", False) == 200
    assert await _shielded(web) == set()


@pytest.mark.parametrize(
    ("route", "flag"), [("/shield", "shielded"), ("/verify", "verified")]
)
async def test_main_stays_guarded_and_verified(
    web: WebParts, route: str, flag: str
) -> None:
    client, _, _, store, _, _, _ = web
    await login(client)
    await store.ensure_session("web:main", "web")
    reply = await client.post(route, json={"thread": "web:main", flag: False})
    assert (reply.status_code, reply.text) == (
        409,
        "Main is always guarded and verified",
    )


async def test_guarding_refuses_an_unknown_chat_or_a_bad_value(web: WebParts) -> None:
    client, _, _, store, manager, _, _ = web
    await login(client)
    await store.ensure_session("web:a", "web")
    assert await _shield(web, "web:nope") == 404
    assert await _shield(web, "web:a", "yes") == 400
    assert await _shielded(web) == set()
    assert await manager.channel("web:nope") is None


async def test_a_guarded_chat_is_refused_until_it_is_unguarded(web: WebParts) -> None:
    client, _, _, store, _, _, _ = web
    await login(client)
    await store.ensure_session("web:a", "web")
    await _shield(web, "web:a")
    reply = await client.post("/delete", json={"thread": "web:a"})
    assert (reply.status_code, reply.text) == (409, "it is guarded; unguard it first")
    assert await store.channel("web:a") == "web"

    await _shield(web, "web:a", False)
    reply = await client.post("/delete", json={"thread": "web:a"})
    assert reply.status_code == 200
    assert await store.channel("web:a") is None


async def test_every_open_page_hears_of_a_guard_however_it_was_set(
    tmp_path: Path, sock_path: Path
) -> None:
    async with web_cockpit(tmp_path, sock_path, FakeProvider([])) as (app, client, _):
        await app.store.ensure_session("web:a", "web")
        frames = app.hub.listen()
        await client.post("/shield", json={"thread": "web:a", "shielded": True})
        assert frames.get_nowait() == {"type": "squads"}
        await on_web(app, "/session unguard a", "web:main")
        seen = [frames.get_nowait() for _ in range(frames.qsize())]
        assert {"type": "squads"} in seen


async def _verify(web: WebParts, thread: str, verified: object = True) -> int:
    body = {"thread": thread, "verified": verified}
    return (await web[0].post("/verify", json=body)).status_code


async def test_verifying_needs_the_owners_login_and_a_saved_chat(
    web: WebParts,
) -> None:
    client, _, _, store, _, _, _ = web
    await store.ensure_session("web:a", "web")
    assert await _verify(web, "web:a") == 401
    await login(client)
    assert await _verify(web, "web:nope") == 404
    assert await _verify(web, "web:a", "yes") == 400
    assert not await store.verified("web:a")


async def test_a_verified_chat_is_guarded_until_unverified(web: WebParts) -> None:
    client, _, _, store, _, _, _ = web
    await login(client)
    await store.ensure_session("web:a", "web")
    assert await _verify(web, "web:a") == 200
    assert await store.verified("web:a") and await store.shielded("web:a")
    assert await _shield(web, "web:a", False) == 409
    assert await _verify(web, "web:a", False) == 200
    assert await _shield(web, "web:a", False) == 200


async def test_sessions_says_a_chat_on_the_owners_surface_is_verifiable(
    web: WebParts,
) -> None:
    client, _, _, store, _, _, _ = web
    await store.ensure_session("web:a", "web")
    await login(client)
    rows = (await client.get("/sessions")).json()
    assert [r["verifiable"] for r in rows if r["thread"] == "web:a"] == [True]
