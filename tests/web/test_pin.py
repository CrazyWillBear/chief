"""Pinned sidebar chats: the ``/pin`` route and what ``/sessions`` then says."""

from sqlalchemy.ext.asyncio import AsyncEngine

from tests.web.test_web import WebParts, build_app, login, web

__all__ = ["web"]  # the fixture, imported for these tests


async def _pinned(web: WebParts) -> set[str]:
    rows = (await web[0].get("/sessions")).json()
    return {row["thread"] for row in rows if row["pinned"]}


async def _pin(web: WebParts, thread: str, pinned: object = True) -> int:
    body = {"thread": thread, "pinned": pinned}
    return (await web[0].post("/pin", json=body)).status_code


async def test_pin_requires_auth(web: WebParts) -> None:
    client, _, _, store, _, _, _ = web
    await store.ensure_session("web:a", "web")

    assert await _pin(web, "web:a") == 401

    await login(client)
    assert await _pinned(web) == set()


async def test_pin_and_unpin_show_in_the_session_list(web: WebParts) -> None:
    client, _, _, store, _, _, _ = web
    await login(client)
    await store.ensure_session("web:a", "web")
    await store.ensure_session("+15551234567", "imessage")

    assert await _pin(web, "+15551234567") == 200
    assert await _pinned(web) == {"+15551234567"}
    assert await _pin(web, "+15551234567", False) == 200
    assert await _pinned(web) == set()


async def test_pin_refuses_an_unknown_session_or_a_bad_value(web: WebParts) -> None:
    client, _, _, store, manager, hub, _ = web
    await login(client)
    await store.ensure_session("web:a", "web")
    queue = hub.listen()

    assert await _pin(web, "web:nope") == 404
    assert await _pin(web, "") == 404
    assert await _pin(web, "web:a", "yes") == 400

    assert await _pinned(web) == set()
    assert await manager.channel("web:nope") is None
    assert queue.empty()


async def test_a_pin_is_told_to_every_open_page(web: WebParts) -> None:
    client, _, _, store, _, hub, _ = web
    await login(client)
    await store.ensure_session("web:a", "web")
    elsewhere, sidebar_only = hub.listen("web:main"), hub.listen()

    await _pin(web, "web:a")

    frame = {"type": "pin", "thread": "web:a", "pinned": True}
    assert elsewhere.get_nowait() == sidebar_only.get_nowait() == frame


async def test_a_pin_outlives_a_restart_and_a_clear(engine: AsyncEngine) -> None:
    before = build_app(engine)[1]
    await login(before[0])
    await before[3].ensure_session("web:a", "web")
    await _pin(before, "web:a")
    assert await before[4].clear("web:a")

    after = build_app(engine)[1]
    await login(after[0])

    assert await _pinned(after) == {"web:a"}


async def test_deleting_a_chat_drops_its_pin(web: WebParts) -> None:
    client, _, _, store, _, _, _ = web
    await login(client)
    await store.ensure_session("web:a", "web")
    await _pin(web, "web:a")

    await client.post("/delete", json={"thread": "web:a"})
    await store.ensure_session("web:a", "web")

    assert await _pinned(web) == set()
