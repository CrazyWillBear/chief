"""The sidebar's squad routes through the real daemon: moves, refusals, auth, frames."""

import asyncio
from pathlib import Path
from typing import Any, cast

import httpx
from starlette.applications import Starlette

from chief.squads.seats import Deletion
from chief.squads.service import SquadService
from chief.web.squad_routes import build_squad_routes
from tests.boot.test_app import web_cockpit
from tests.fakes import FakeProvider, text_turn
from tests.peers.test_peers import Ticks, owner
from tests.squads.test_squad_daemon import on_web, state

SQUAD_ROUTES = (
    "/squads",
    "/squads/create",
    "/squads/add",
    "/squads/remove",
    "/squads/leader",
    "/squads/delete",
)


def drained(frames: asyncio.Queue[dict[str, Any]]) -> list[dict[str, Any]]:
    out = []
    while not frames.empty():
        out.append(frames.get_nowait())
    return out


async def test_the_list_gives_each_squads_leader_members_and_made_sessions(
    tmp_path: Path, sock_path: Path
) -> None:
    async with web_cockpit(tmp_path, sock_path, FakeProvider([])) as (app, client, _):
        await client.post("/squads/create", json={"leader": "lead", "member": "a"})
        await on_web(app, "/squad add squad-1 b")
        body = (await client.get("/squads")).json()
        assert body["models"] == sorted(body["models"])
        assert body["squads"] == [
            {
                "name": "squad-1",
                "leader": "web:lead",
                "members": ["web:a", "web:b"],
                "made": ["web:lead", "web:a", "web:b"],
            }
        ]


async def test_each_post_makes_its_move(tmp_path: Path, sock_path: Path) -> None:
    provider = FakeProvider([text_turn("ok")])  # the promoted leader's first turn
    async with web_cockpit(tmp_path, sock_path, provider) as (app, client, _):
        ticks = Ticks(app)
        created = {"leader": "lead", "member": "a"}
        assert (await client.post("/squads/create", json=created)).status_code == 200
        assert await state(app) == {"squad-1": ("web:lead", ["web:a"])}

        added = {"squad": "squad-1", "session": "b", "model": None, "effort": ""}
        assert (await client.post("/squads/add", json=added)).status_code == 200
        assert await state(app) == {"squad-1": ("web:lead", ["web:a", "web:b"])}

        removed = {"squad": "squad-1", "session": "b"}
        assert (await client.post("/squads/remove", json=removed)).status_code == 200
        promoted = {"squad": "squad-1", "session": "a", "leaving": False}
        assert (await client.post("/squads/leader", json=promoted)).status_code == 200
        assert await state(app) == {"squad-1": ("web:a", ["web:lead"])}

        await ticks.wait("web:a")  # a busy session's delete is refused
        gone = {"squad": "squad-1", "sessions": True}
        assert (await client.post("/squads/delete", json=gone)).status_code == 200
        assert await state(app) == {}


async def test_a_refused_move_is_a_409_with_the_reason_and_writes_nothing(
    tmp_path: Path, sock_path: Path
) -> None:
    async with web_cockpit(tmp_path, sock_path, FakeProvider([])) as (app, client, _):
        await on_web(app, "/squad new site")
        await on_web(app, "/squad add site a")
        main = {"leader": "fresh", "member": "main"}
        resp = await client.post("/squads/create", json=main)
        assert resp.status_code == 409
        assert "is your main chat" in resp.text
        missing = {"squad": "nope", "session": "a"}
        resp = await client.post("/squads/remove", json=missing)
        assert resp.status_code == 409
        assert "no squad called" in resp.text
        assert await state(app) == {"site": ("web:lead", ["web:a"])}


async def test_every_squad_route_answers_401_without_the_owner_login(
    tmp_path: Path, sock_path: Path
) -> None:
    async with web_cockpit(tmp_path, sock_path, FakeProvider([])) as (app, _, _):
        assert app.web_server is not None
        anonymous = httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app.web_server.app), base_url="http://web"
        )
        assert (await anonymous.get("/squads")).status_code == 401
        for route in SQUAD_ROUTES[1:]:
            resp = await anonymous.post(route, json={"leader": "lead", "member": "a"})
            assert resp.status_code == 401
        await anonymous.aclose()
        assert await state(app) == {}


async def test_a_squad_change_sends_a_squads_frame_however_it_is_made(
    tmp_path: Path, sock_path: Path
) -> None:
    async with web_cockpit(tmp_path, sock_path, FakeProvider([])) as (
        app,
        client,
        frames,
    ):
        await client.post("/squads/create", json={"leader": "lead", "member": "a"})
        assert {"type": "squads"} in drained(frames)

        await on_web(app, "/squad add squad-1 b")
        assert {"type": "squads"} in drained(frames)

        await client.post("/delete", json={"thread": "web:b"})
        assert {"type": "squads"} in drained(frames)


async def test_a_session_added_with_a_model_and_effort_runs_on_them(
    tmp_path: Path, sock_path: Path
) -> None:
    provider = FakeProvider([text_turn("ok")])
    async with web_cockpit(tmp_path, sock_path, provider) as (app, client, _):
        await on_web(app, "/squad new site")
        added = {"squad": "site", "session": "api", "model": "v/opus", "effort": "high"}
        assert (await client.post("/squads/add", json=added)).status_code == 200
        # A member takes no owner text, so take it out before writing to it.
        await on_web(app, "/squad remove site api")
        await app.dispatcher.handle(owner("web", "web:api", "hello"))
        assert provider.models[-1] == "v/opus"
        assert provider.samplings[-1].effort == "high"


class _KeepsBusyChat:
    """Stands in for the service: the squad goes, but a busy made chat stayed."""

    async def delete(self, squad: str, *, sessions: bool = False) -> Deletion:
        return Deletion(sessions=[], kept=["web:beta"])


async def test_a_delete_that_keeps_a_busy_chat_says_so_as_a_409() -> None:
    routes = build_squad_routes(cast(SquadService, _KeepsBusyChat()), frozenset())
    transport = httpx.ASGITransport(app=Starlette(routes=routes))
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        reply = await client.post(
            "/squads/delete", json={"squad": "crew", "sessions": True}
        )
    assert reply.status_code == 409
    assert "beta" in reply.text
