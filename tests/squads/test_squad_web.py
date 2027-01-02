"""The sidebar's squad routes through the real daemon: moves, refusals, auth, frames."""

import asyncio
import json
import time
from pathlib import Path
from typing import Any, cast

import httpx
import pytest
from sqlalchemy import delete
from starlette.applications import Starlette

from chief.adapters.base import SYSTEM, Message
from chief.approvals import ApprovalBroker
from chief.hooks.context import SquadSeat
from chief.persistence.chat_schedules import SCHEDULES_CHANGED
from chief.persistence.models import SessionRow
from chief.persistence.squads import SquadStore
from chief.squads.board import Board
from chief.squads.outcomes import Deletion
from chief.squads.service import SquadService
from chief.squads.text import CARD_WARNING
from chief.squads.view import SquadView
from chief.web.squad_routes import build_squad_routes
from tests.boot.test_app import web_cockpit
from tests.boot.test_auto_mode_checks import cockpit, write
from tests.fakes import FakeProvider, text_turn, tool_turn
from tests.peers.test_peers import Ticks, owner
from tests.squads.test_squad_cards import cards
from tests.squads.test_squad_daemon import (
    assert_owners_mail,
    on_web,
    pings,
    post_to,
    squad_of_two,
    state,
    wakes_done,
)
from tests.squads.test_squad_tool import answer, next_card, wake
from tests.squads.test_temporary_daemon import finish, provider_for, reported

SQUAD_ROUTES = (
    "/squads",
    "/squads/create",
    "/squads/add",
    "/squads/place",
    "/squads/remove",
    "/squads/leader",
    "/squads/delete",
    "/squads/post",
    "/squads/read",
    "/squads/tasks",
    "/squads/repo",
    "/squads/instructions",
    "/squads/limit",
    "/squads/stop",
    "/squads/resume",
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
        [crew] = await SquadStore(app.store._factory).all()
        assert body["squads"] == [
            {
                "key": crew.key,
                "name": "squad-1",
                "leader": "web:lead",
                "members": ["web:a", "web:b"],
                "made": ["web:lead", "web:a", "web:b"],
                "stopped": False,
                "members_talk": True,
                "waiting": 0,
                "unread": False,
                "instructions": False,
            }
        ]


async def test_the_list_counts_a_squads_cards_waiting_on_the_owner(
    tmp_path: Path, sock_path: Path
) -> None:
    provider = FakeProvider([])
    provider.route(
        "LEAD-WRITE",
        [
            tool_turn("write_file", {"path": "probe.txt", "content": "hi"}),
            text_turn("wrote"),
        ],
    )
    async with web_cockpit(tmp_path, sock_path, provider) as (app, client, _):
        await client.post("/squads/create", json={"leader": "lead", "member": "a"})
        pending = wake(app, "web:lead", "LEAD-WRITE")
        card = await next_card(app, "web:lead")
        assert (await squad_listed(client))["waiting"] == 1

        answer(app, "web:lead", f"no {card}")
        await pending
        assert (await squad_listed(client))["waiting"] == 0


async def test_the_list_says_which_squads_are_stopped(
    tmp_path: Path, sock_path: Path
) -> None:
    # The leader's turn on the stop notice has no route; it takes this reply.
    provider = FakeProvider([text_turn("noted")])
    async with web_cockpit(tmp_path, sock_path, provider) as (app, client, _):
        await client.post("/squads/create", json={"leader": "lead", "member": "a"})
        assert (await squad_listed(client))["stopped"] is False

        await on_web(app, "/squad stop squad-1")
        assert (await squad_listed(client))["stopped"] is True


async def squad_listed(client: httpx.AsyncClient) -> dict[str, Any]:
    """The one squad ``GET /squads`` lists."""
    listed: list[dict[str, Any]] = (await client.get("/squads")).json()["squads"]
    [squad] = listed
    return squad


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
        ticks = Ticks(app)
        promoted = {"squad": "squad-1", "session": "a", "leaving": False}
        assert (await client.post("/squads/leader", json=promoted)).status_code == 200
        assert await state(app) == {"squad-1": ("web:a", ["web:lead"])}

        await ticks.wait("web:a")  # a busy session's delete is refused
        gone = {"squad": "squad-1", "sessions": True}
        assert (await client.post("/squads/delete", json=gone)).status_code == 200
        assert await state(app) == {}


async def test_a_squad_can_be_made_with_no_member(
    tmp_path: Path, sock_path: Path
) -> None:
    async with web_cockpit(tmp_path, sock_path, FakeProvider([])) as (app, client, _):
        resp = await client.post("/squads/create", json={"leader": "lead"})
        assert (resp.status_code, resp.text) == (200, CARD_WARNING)
        assert await state(app) == {"squad-1": ("web:lead", [])}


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


async def test_overlapping_removals_each_act_on_the_squad_as_the_last_left_it(
    tmp_path: Path, sock_path: Path
) -> None:
    async with web_cockpit(tmp_path, sock_path, FakeProvider([])) as (app, client, _):
        await on_web(app, "/squad new site")
        for member in ("a", "b", "c"):
            await on_web(app, f"/squad add site {member}")
        out = {"squad": "site", "session": "b"}
        first, reply, second = await asyncio.gather(
            client.post("/squads/remove", json=out),
            on_web(app, "/squad remove site c"),
            client.post("/squads/remove", json=out),
        )
        assert reply == "c left squad site"
        assert {(r.status_code, r.text) for r in (first, second)} == {
            (200, ""),
            (409, "b is not in squad site"),
        }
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
        assert (await anonymous.get("/squads/page?squad=site")).status_code == 401
        assert (await anonymous.get("/proxy?thread=web:a")).status_code == 401
        assert (await anonymous.post("/proxy", json={})).status_code == 401
        await anonymous.aclose()
        assert await state(app) == {}


async def test_the_page_reads_and_changes_a_chats_proxy(
    tmp_path: Path, sock_path: Path
) -> None:
    async with web_cockpit(tmp_path, sock_path, FakeProvider([])) as (app, client, _):
        for thread in ("web:main", "web:lead", "web:a"):
            await app.store.ensure_session(thread, "web")
        read = "/proxy?thread=web:lead"
        shown = (await client.get(read)).json()
        assert shown["proxy"] is None
        assert shown["choices"][0] == "web:main" and "web:a" in shown["choices"]

        chosen = {"thread": "web:lead", "proxy": "web:a"}
        assert (await client.post("/proxy", json=chosen)).status_code == 200
        assert (await client.get(read)).json()["proxy"] == "web:a"
        nested = await client.post("/proxy", json={"thread": "web:a", "proxy": "on"})
        assert nested.status_code == 409 and "can't have a proxy" in nested.text
        assert (await client.get("/proxy?thread=web:a")).json()["choices"] == []
        cleared = {"thread": "web:lead", "proxy": ""}
        assert (await client.post("/proxy", json=cleared)).status_code == 200
        assert (await client.get(read)).json()["proxy"] is None


async def test_the_page_can_choose_a_primary_that_has_no_session_yet(
    tmp_path: Path, sock_path: Path
) -> None:
    async with web_cockpit(tmp_path, sock_path, FakeProvider([])) as (app, client, _):
        await app.store.ensure_session("web:lead", "web")
        async with app.store._factory() as db:  # nothing in chief can delete Main
            await db.execute(
                delete(SessionRow).where(SessionRow.thread_key == "web:main")
            )
            await db.commit()
        [primary, *_] = (await client.get("/proxy?thread=web:lead")).json()["choices"]
        chosen = {"thread": "web:lead", "proxy": primary}
        resp = await client.post("/proxy", json=chosen)
        assert (resp.status_code, resp.text) == (200, "")
        shown = (await client.get("/proxy?thread=web:lead")).json()
        assert shown["proxy"] == "web:main"


async def test_joining_a_squad_from_the_page_says_that_the_proxy_went(
    tmp_path: Path, sock_path: Path
) -> None:
    async with web_cockpit(tmp_path, sock_path, FakeProvider([])) as (app, client, _):
        for thread in ("web:main", "web:lead", "web:a", "web:b"):
            await app.store.ensure_session(thread, "web")
            await on_web(app, "/proxy on", thread)
        joined = {"leader": "lead", "member": "a"}
        resp = await client.post("/squads/create", json=joined)
        assert resp.text.startswith("a no longer has a proxy")
        assert resp.text.endswith(f"; {CARD_WARNING}")  # the package is missing
        added = {"squad": "squad-1", "session": "b"}
        resp = await client.post("/squads/add", json=added)
        assert resp.text.startswith("b no longer has a proxy")
        promoted = {"squad": "squad-1", "session": "b"}
        resp = await client.post("/squads/leader", json=promoted)
        assert resp.text.startswith("lead no longer has a proxy")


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


@pytest.mark.parametrize("pin, other", [("off", "on"), ("on", "off")])
async def test_a_squad_made_on_the_page_keeps_its_setting_through_a_leader_change(
    tmp_path: Path,
    sock_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    pin: str,
    other: str,
) -> None:
    script = [write(tmp_path / "out.txt"), text_turn("stopped")]
    async with cockpit(tmp_path, sock_path, monkeypatch, script) as box:
        ticks = Ticks(box.app)
        for thread, word in (("web:boss", pin), ("web:next", other)):
            await box.app.store.ensure_session(thread, "web")
            await on_web(box.app, f"/auto-mode-this-session {word}", thread)
        made = {"leader": "boss", "member": "next"}
        assert (await box.client.post("/squads/create", json=made)).status_code == 200
        # Before any call the package would have to decide.
        change = {"squad": "squad-1", "session": "next"}
        assert (await box.client.post("/squads/leader", json=change)).status_code == 200
        await ticks.wait("web:next")
        assert box.target.exists() is (pin == "on")
        assert len(box.asked) == (pin == "on")
        assert len(cards(box.app)) == (pin == "off")


@pytest.mark.parametrize("pin", ["on", "off"])
async def test_a_squad_made_on_the_page_warns_when_auto_mode_is_off(
    tmp_path: Path,
    sock_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    pin: str,
) -> None:
    async with cockpit(tmp_path, sock_path, monkeypatch, []) as box:
        await box.app.store.ensure_session("web:boss", "web")
        await on_web(box.app, f"/auto-mode-this-session {pin}", "web:boss")
        made = {"leader": "boss", "member": "next"}
        reply = await box.client.post("/squads/create", json=made)
        warning = CARD_WARNING if pin == "off" else ""
        assert (reply.status_code, reply.text) == (200, warning)


@pytest.mark.parametrize("on_page", [True, False])
async def test_a_squad_the_owner_makes_whose_setting_could_not_be_read_is_off(
    tmp_path: Path, sock_path: Path, monkeypatch: pytest.MonkeyPatch, on_page: bool
) -> None:
    read = SquadView.seat
    failed: list[str] = []

    async def seat(view: SquadView, thread_key: str) -> SquadSeat | None:
        found = await read(view, thread_key)
        if found and not failed:
            failed.append(thread_key)
            raise OSError("disk I/O error")
        return found

    monkeypatch.setattr(SquadView, "seat", seat)
    async with cockpit(tmp_path, sock_path, monkeypatch, []) as box:
        if on_page:
            made = {"leader": "boss", "member": "next"}
            reply = await box.client.post("/squads/create", json=made)
            assert reply.status_code == 200
        else:
            await on_web(box.app, "/squad new --members next", "web:boss")
        assert failed == ["web:boss"]
        setting = await on_web(box.app, "/auto-mode-this-session", "web:boss")
        assert setting.startswith("auto mode is manual for squad squad-1")


async def test_a_delete_says_which_guarded_chats_it_skipped(
    tmp_path: Path, sock_path: Path
) -> None:
    async with web_cockpit(tmp_path, sock_path, FakeProvider([])) as (app, client, _):
        await client.post("/squads/create", json={"leader": "lead", "member": "a"})
        await on_web(app, "/session guard a", "web:main")
        reply = await client.post(
            "/squads/delete", json={"squad": "squad-1", "sessions": True}
        )
        assert (reply.status_code, reply.text) == (
            200,
            "Deleted the squad; skipped 1 guarded: a",
        )
        left = {row["thread"] for row in (await client.get("/sessions")).json()}
        assert "web:a" in left and "web:lead" not in left


@pytest.mark.parametrize("keep", [True, False])
async def test_a_squad_delete_ends_a_made_chats_command_unless_kept(
    tmp_path: Path, sock_path: Path, keep: bool
) -> None:
    async with web_cockpit(tmp_path, sock_path, FakeProvider([])) as (app, client, _):
        await client.post("/squads/create", json={"leader": "lead", "member": "a"})
        command = await app.cron_service.create(
            description="backup",
            spec="@every 60",
            wake_channel="web",
            wake_thread="web:a",
            command="ls",
        )
        body = {"squad": "squad-1", "sessions": True, "keep_commands": keep}

        assert (await client.post("/squads/delete", json=body)).status_code == 200

        assert await app.store.channel("web:a") is None
        remaining = [row.id for row in await app.cron_service.list_enabled()]
        assert remaining == ([command] if keep else [])


async def test_a_squad_delete_changes_nothing_when_a_chats_schedules_changed(
    tmp_path: Path, sock_path: Path
) -> None:
    async with web_cockpit(tmp_path, sock_path, FakeProvider([])) as (app, client, _):
        await client.post("/squads/create", json={"leader": "lead", "member": "a"})
        shown = (await client.get("/delete", params={"thread": "web:a"})).json()["ids"]
        await app.cron_service.create(
            description="backup",
            spec="@every 60",
            wake_channel="web",
            wake_thread="web:a",
            command="ls",
        )
        body = {"squad": "squad-1", "sessions": True, "schedules": shown}

        refused = await client.post("/squads/delete", json=body)

        assert (refused.status_code, refused.text) == (409, SCHEDULES_CHANGED)
        assert (await client.get("/squads")).json()["squads"] != []
        assert await app.store.channel("web:a") == "web"
        assert await app.store.channel("web:lead") == "web"

        now = (await client.get("/delete", params={"thread": "web:a"})).json()
        body["schedules"] = now["ids"]
        assert (await client.post("/squads/delete", json=body)).status_code == 200
        assert await app.cron_service.list_enabled() == []


class _KeepsBusyChat:
    """Stands in for the service: the squad goes, but a busy made chat stayed."""

    async def delete(
        self,
        squad: str,
        *,
        sessions: bool = False,
        keep_commands: bool = False,
        shown: object = None,
    ) -> Deletion:
        return Deletion(sessions=[], kept=["web:beta"])


async def test_a_member_is_placed_as_it_joins_or_later(
    tmp_path: Path, sock_path: Path
) -> None:
    async with web_cockpit(tmp_path, sock_path, FakeProvider([])) as (_, client, _q):

        async def post(path: str, **body: Any) -> httpx.Response:
            return await client.post(path, json={"squad": "squad-1", **body})

        async def members() -> list[str]:
            [squad] = (await client.get("/squads")).json()["squads"]
            listed: list[str] = squad["members"]
            return listed

        await post("/squads/create", leader="lead", member="a")
        assert (await post("/squads/add", session="b", before="web:a")).is_success
        assert await members() == ["web:b", "web:a"]
        assert (await post("/squads/place", session="web:b", before=None)).is_success
        assert await members() == ["web:a", "web:b"]
        refused = await post("/squads/place", session="web:lead", before="web:a")
        assert refused.status_code == 409 and "stays first" in refused.text


async def test_the_list_says_who_a_squad_would_refuse(
    tmp_path: Path, sock_path: Path
) -> None:
    async with web_cockpit(tmp_path, sock_path, FakeProvider([])) as (_, client, _q):
        problems = (await client.get("/squads")).json()["problems"]
        refused = await client.post(
            "/squads/create", json={"leader": "lead", "member": "web:main"}
        )
        assert refused.status_code == 409
        assert problems["web:main"]["join"] == refused.text


async def test_a_delete_that_keeps_a_busy_chat_says_so_as_a_409() -> None:
    async def covered(thread_key: str) -> bool:
        return True

    routes = build_squad_routes(
        cast(SquadService, _KeepsBusyChat()),
        frozenset(),
        ApprovalBroker(),
        covered,
        cast(Board, None),
        covered,
    )
    transport = httpx.ASGITransport(app=Starlette(routes=routes))
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        reply = await client.post(
            "/squads/delete", json={"squad": "crew", "sessions": True}
        )
    assert reply.status_code == 409
    assert "beta" in reply.text


async def test_the_page_can_add_a_temporary_session_with_its_job(
    tmp_path: Path, sock_path: Path
) -> None:
    provider = FakeProvider([text_turn("counted"), text_turn("ok"), text_turn("ok")])
    async with web_cockpit(tmp_path, sock_path, provider) as (app, client, _):
        ticks = Ticks(app)
        await client.post("/squads/create", json={"leader": "lead", "member": "a"})
        added: dict[str, Any] = {"squad": "squad-1", "session": "job"}
        added |= {"temporary": True, "message": ""}
        refused = await client.post("/squads/add", json=added)
        assert refused.status_code == 409 and "needs a first message" in refused.text
        added["message"] = "count the files"
        assert (await client.post("/squads/add", json=added)).status_code == 200
        await ticks.wait("web:job")
        first = json.dumps(provider.calls[0])
        assert "count the files" in first and "You are temporary" in first
        await assert_owners_mail(app, "web:job", "count the files")
        await ticks.wait("web:lead")  # it stopped without finishing: the usual notice
        assert "web:job" in (await state(app))["squad-1"][1]


async def test_a_finished_session_is_listed_apart_and_still_opens(
    tmp_path: Path, sock_path: Path
) -> None:
    provider = provider_for(job=[finish()])
    async with web_cockpit(tmp_path, sock_path, provider) as (app, client, _):
        await client.post("/squads/create", json={"leader": "lead", "member": "a"})
        added = {"squad": "squad-1", "session": "job", "message": "count"}
        before = time.time()
        await client.post("/squads/add", json={**added, "temporary": True})
        await reported(app, "42 files")
        await client.post("/squads/delete", json={"squad": "squad-1"})

        body = (await client.get("/squads")).json()
        assert body["squads"] == []
        [done] = body["finished"]
        assert (done["thread"], done["squad"]) == ("web:job", "squad-1")
        assert before <= done["at"] <= time.time()
        assert done["shielded"] is False
        await on_web(app, "/session guard job", "web:main")
        [done] = (await client.get("/squads")).json()["finished"]
        assert done["shielded"] is True
        listed = {row["thread"] for row in (await client.get("/sessions")).json()}
        assert "web:job" not in listed and "web:lead" in listed
        history = (await client.get("/history?thread=web:job")).json()
        assert "count" in json.dumps(history)
        sent = await client.post("/send", json={"thread": "web:job", "text": "hello"})
        assert "has finished its job" in sent.text


async def test_a_members_turn_and_post_send_the_page_frames_but_others_do_not(
    tmp_path: Path, sock_path: Path
) -> None:
    provider = FakeProvider([])
    provider.route(
        "go post", [tool_turn("group_chat", {"text": "hi team"}), text_turn("posted")]
    )
    provider.route("hi team", [text_turn("read")])  # the leader reads the post
    provider.route("solo", [text_turn("fine")])
    async with squad_of_two(tmp_path, sock_path, provider) as app:
        await app.store.ensure_session("web:solo", "web")
        ticks, frames = Ticks(app), app.hub.listen()

        # The owner's own text is refused in a member's thread; a system turn runs it.
        await app.dispatcher.handle(Message("web", SYSTEM, "web:a", "go post"))
        await ticks.wait("web:a")
        seen = drained(frames)
        assert {"type": "activity", "thread": "web:a"} in seen
        assert {"type": "squads"} in seen

        await app.dispatcher.handle(owner("web", "web:solo", "solo"))
        await ticks.wait("web:solo")
        assert not [
            f
            for f in drained(frames)
            if f["type"] == "activity" and f["thread"] == "web:solo"
        ]


async def test_a_paused_pair_of_the_squad_shows_on_its_page_and_resumes(
    tmp_path: Path, sock_path: Path
) -> None:
    provider = FakeProvider([post_to("@a ping 0"), text_turn("posted")])
    provider.route("New, from a,", pings("a", 15))
    provider.route("New, from lead,", pings("lead", 15))
    async with web_cockpit(tmp_path, sock_path, provider) as (app, client, _):
        await client.post("/squads/create", json={"leader": "lead", "member": "a"})
        await app.dispatcher.handle(owner("web", "web:lead", "go"))
        await wakes_done(app)  # ends once nothing wakes either of the pair
        page = await client.get("/squads/page", params={"squad": "squad-1"})
        assert page.json()["paused"] == [["web:a", "web:lead"]]

        reply = await client.post(
            "/squads/resume-pair", json={"a": "web:a", "b": "web:lead"}
        )
        assert reply.status_code == 200 and reply.text.startswith("resumed")
        page = await client.get("/squads/page", params={"squad": "squad-1"})
        assert page.json()["paused"] == []
        await wakes_done(app)


async def test_no_member_is_placed_above_the_leader(
    tmp_path: Path, sock_path: Path
) -> None:
    async with web_cockpit(tmp_path, sock_path, FakeProvider([])) as (app, client, _):
        await on_web(app, "/squad new site")
        await on_web(app, "/squad add site a")
        await on_web(app, "/squad add site b")
        above = {"squad": "site", "before": "web:lead"}
        for path, who in (("/squads/place", "b"), ("/squads/add", "c")):
            refused = await client.post(path, json={**above, "session": who})
            assert (refused.status_code, refused.text) == (
                409,
                "the leader stays first",
            )
        assert await state(app) == {"site": ("web:lead", ["web:a", "web:b"])}


async def test_the_list_says_what_a_drop_should_warn_of(
    tmp_path: Path, sock_path: Path
) -> None:
    async with web_cockpit(tmp_path, sock_path, FakeProvider([])) as (app, client, _):
        for leader in ("lead", "boss"):
            await client.post("/squads/create", json={"leader": leader})
        squads = app.dispatcher._manager.squads
        assert isinstance(squads, SquadService)
        await squads.set_instructions("squad-1", "keep the receipts", "")
        await app.store.ensure_session("web:x", "web")
        await app.store.ensure_session("+15550000000", "imessage")
        await squads.set_proxy("web:x", "web:main")
        body = (await client.get("/squads")).json()
        assert [s["instructions"] for s in body["squads"]] == [True, False]
        assert body["proxied"] == ["web:x"]
        assert body["outside"] == ["+15550000000"]
