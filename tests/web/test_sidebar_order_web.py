"""The sidebar's own order through the real daemon: moves, pins, undo, a restart."""

import asyncio
from pathlib import Path
from typing import Any

import httpx

from chief.boot.app import App
from chief.web.order_routes import MAX_KEY_CHARS, MAX_KEYS
from tests.boot.test_app import web_cockpit
from tests.fakes import FakeProvider

SHOWN = ["web:a", "web:b", "web:c"]


def _sent(frames: asyncio.Queue[dict[str, Any]], kind: str) -> list[dict[str, Any]]:
    seen = [frames.get_nowait() for _ in range(frames.qsize())]
    return [frame for frame in seen if frame["type"] == kind]


async def _seed(app: App) -> None:
    for thread in SHOWN:
        await app.store.ensure_session(thread, "web")


async def _move(client: httpx.AsyncClient, **body: Any) -> httpx.Response:
    asked = {"key": "web:c", "before": "web:a", "shown": SHOWN, **body}
    return await client.post("/order", json=asked)


async def _order(client: httpx.AsyncClient) -> list[str]:
    listed: list[str] = (await client.get("/order")).json()
    return listed


async def _pinned(client: httpx.AsyncClient) -> set[str]:
    rows = (await client.get("/sessions")).json()
    return {row["thread"] for row in rows if row["pinned"]}


async def test_the_order_needs_the_owners_login(
    tmp_path: Path, sock_path: Path
) -> None:
    async with web_cockpit(tmp_path, sock_path, FakeProvider([])) as (_, client, _q):
        client.cookies.clear()
        assert (await client.get("/order")).status_code == 401
        assert (await _move(client)).status_code == 401
        assert (await client.post("/order/undo", json={})).status_code == 401


async def test_a_move_is_told_to_every_page_and_survives_a_restart(
    tmp_path: Path, sock_path: Path
) -> None:
    async with web_cockpit(tmp_path, sock_path, FakeProvider([])) as (app, client, _q):
        await _seed(app)
        frames = app.hub.listen()  # a page watching no chat
        assert await _order(client) == []
        moved = await _move(client)
        now = ["web:c", "web:a", "web:b"]
        assert moved.json() == {"was": [], "now": now}
        assert _sent(frames, "order") == [{"type": "order", "order": now}]
        assert await _pinned(client) == set()
    async with web_cockpit(tmp_path, sock_path, FakeProvider([])) as (_, client, _q):
        assert await _order(client) == now


async def test_a_move_can_pin_and_its_undo_unpins(
    tmp_path: Path, sock_path: Path
) -> None:
    async with web_cockpit(tmp_path, sock_path, FakeProvider([])) as (app, client, _q):
        await _seed(app)
        frames = app.hub.listen()
        done = (await _move(client, pinned=True)).json()
        assert await _pinned(client) == {"web:c"}
        assert _sent(frames, "pin") == [
            {"type": "pin", "thread": "web:c", "pinned": True}
        ]
        undo = {"key": "web:c", "pinned": False, **done}
        assert (await client.post("/order/undo", json=undo)).is_success
        assert await _order(client) == []
        assert await _pinned(client) == set()


async def test_a_squad_moves_with_its_leader_whose_pin_it_shares(
    tmp_path: Path, sock_path: Path
) -> None:
    async with web_cockpit(tmp_path, sock_path, FakeProvider([])) as (app, client, _q):
        await _seed(app)
        await client.post("/squads/create", json={"leader": "b", "member": "c"})
        [squad] = (await client.get("/squads")).json()["squads"]
        key = squad["key"]
        shown = ["web:a", key, "web:b"]
        await _move(client, key=key, shown=shown, pinned=True)
        assert await _order(client) == [key, "web:b", "web:a"]
        assert await _pinned(client) == {"web:b"}


async def test_an_undo_after_another_move_is_refused(
    tmp_path: Path, sock_path: Path
) -> None:
    async with web_cockpit(tmp_path, sock_path, FakeProvider([])) as (app, client, _q):
        await _seed(app)
        done = (await _move(client)).json()
        await _move(client, key="web:b")
        undo = await client.post("/order/undo", json={"key": "web:c", **done})
        assert undo.status_code == 409 and "changed since" in undo.text
        assert await _order(client) == ["web:c", "web:b", "web:a"]


async def test_a_bad_move_changes_nothing(tmp_path: Path, sock_path: Path) -> None:
    async with web_cockpit(tmp_path, sock_path, FakeProvider([])) as (app, client, _q):
        await _seed(app)
        for bad in (
            {"key": "web:x"},
            {"key": 3},
            {"before": "web:x"},
            {"shown": "web:c"},
            {"shown": ["web:a", "web:c", "web:c"]},
        ):
            assert (await _move(client, **bad)).status_code == 400
        unsaved = await _move(client, key="web:x", shown=["web:x", *SHOWN], pinned=True)
        assert unsaved.status_code == 404
        assert (await client.post("/order/undo", json={"was": 1})).status_code == 400
        assert await _order(client) == []


async def test_a_chat_deleted_meanwhile_is_neither_moved_nor_made_anew(
    tmp_path: Path, sock_path: Path
) -> None:
    async with web_cockpit(tmp_path, sock_path, FakeProvider([])) as (app, client, _q):
        await _seed(app)
        moved = await _move(client, key="web:x", shown=["web:x", *SHOWN])
        assert (moved.status_code, moved.text) == (404, "that chat is gone")
        assert await _order(client) == []
        for body in (
            {"leader": "web:x", "member": "web:a"},
            {"leader": "web:a", "member": "web:x"},
        ):
            drop = await client.post("/squads/create", json={**body, "existing": True})
            assert (drop.status_code, "is gone" in drop.text) == (409, True)
        await client.post("/squads/create", json={"leader": "web:a"})
        join = {"squad": "squad-1", "session": "web:x", "existing": True}
        refused = await client.post("/squads/add", json=join)
        assert (refused.status_code, "is gone" in refused.text) == (409, True)
        assert "web:x" not in await app.store.channels()


async def test_a_promoted_member_deleted_meanwhile_is_not_made_leader_anew(
    tmp_path: Path, sock_path: Path
) -> None:
    async with web_cockpit(tmp_path, sock_path, FakeProvider([])) as (app, client, _q):
        await _seed(app)
        await client.post("/squads/create", json={"leader": "web:a", "member": "web:b"})
        promoted = {"squad": "squad-1", "session": "web:x", "leaving": True}
        refused = await client.post(
            "/squads/leader", json={**promoted, "existing": True}
        )
        assert (refused.status_code, "is gone" in refused.text) == (409, True)
        assert "web:x" not in await app.store.channels()


async def test_main_can_be_moved_and_lead_before_it_has_a_message(
    tmp_path: Path, sock_path: Path
) -> None:
    async with web_cockpit(tmp_path, sock_path, FakeProvider([])) as (app, client, _q):
        await _seed(app)
        shown = ["web:main", *SHOWN]
        assert (await _move(client, key="web:main", shown=shown)).is_success
        drop = {"leader": "web:main", "member": "web:a", "existing": True}
        assert (await client.post("/squads/create", json=drop)).is_success


async def test_a_line_whose_row_is_gone_says_so(
    tmp_path: Path, sock_path: Path
) -> None:
    async with web_cockpit(tmp_path, sock_path, FakeProvider([])) as (app, client, _q):
        await _seed(app)
        refused = await _move(client, before="web:gone")
        assert refused.status_code == 400
        assert refused.text == "the row you dropped it by is gone, so nothing moved"


async def test_a_list_or_a_key_past_the_cap_is_refused(
    tmp_path: Path, sock_path: Path
) -> None:
    async with web_cockpit(tmp_path, sock_path, FakeProvider([])) as (app, client, _q):
        await _seed(app)
        many = [*SHOWN, *(f"web:{n}" for n in range(MAX_KEYS))]
        long = "web:" + "x" * MAX_KEY_CHARS
        for shown in (many, [*SHOWN, long]):
            assert (await _move(client, shown=shown)).status_code == 400
            undo = {"key": "web:c", "was": shown, "now": []}
            assert (await client.post("/order/undo", json=undo)).status_code == 400
        assert await _order(client) == []
