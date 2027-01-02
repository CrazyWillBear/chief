"""What the message box shows of a chat, over a booted daemon: its subagents, their
cancel route and cards, its model, effort and room, and "shorten now"."""

import asyncio
import json
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import httpx
import pytest

from chief.boot.app import App
from chief.config import AliasSpec, ProfileSpec
from chief.provider.base import Completion, ProviderEvent, Usage
from tests.boot.test_app import DAILY_CHECKIN
from tests.fakes import FakeProvider, text_turn, tool_turn
from tests.subagents.test_subagents_async import (
    SPAWN_PASSES,
    SUB_PROMPT,
    daemon,
    spawn,
    until,
)

CHAT = "web:main"


def reply(text: str, **fields: Any) -> list[ProviderEvent]:
    return [Completion(text=text, **fields)]


class Page:
    """A logged-in browser with one chat open."""

    def __init__(self, app: App, client: httpx.AsyncClient) -> None:
        self.app = app
        self.client = client
        self._queue = app.hub.listen(CHAT)
        self.frames: list[dict[str, Any]] = []

    def _read(self) -> None:
        while not self._queue.empty():
            self.frames.append(self._queue.get_nowait())

    def of(self, kind: str) -> list[dict[str, Any]]:
        self._read()
        return [f for f in self.frames if f["type"] == kind]

    async def latest(
        self, kind: str, wanted: Callable[[dict[str, Any]], Any]
    ) -> dict[str, Any]:
        """Wait until the newest frame of a kind is as wanted."""
        await until(lambda: bool(self.of(kind)) and wanted(self.of(kind)[-1]))
        return self.of(kind)[-1]

    async def rows(self, *statuses: str) -> list[dict[str, Any]]:
        frame = await self.latest(
            "subagents",
            lambda f: [r["status"] for r in f["subagents"]] == list(statuses),
        )
        rows: list[dict[str, Any]] = frame["subagents"]
        return rows

    async def send(self, text: str) -> None:
        response = await self.client.post("/send", json={"thread": CHAT, "text": text})
        assert response.status_code == 202

    async def post(self, path: str, **body: str) -> httpx.Response:
        return await self.client.post(path, json={"thread": CHAT, **body})

    async def opened(self, thread: str = CHAT) -> list[dict[str, Any]]:
        """The frames a page opening a chat now is sent."""
        assert self.app.composer is not None
        watchers = self.app.hub._watchers
        before = len(watchers)

        async def end_stream() -> None:
            await until(lambda: len(watchers) > before)
            composer = self.app.composer
            assert composer is not None
            await until(lambda: composer.idle)
            self.app.hub.close()

        ending = asyncio.create_task(end_stream())
        body = (await self.client.get("/events", params={"thread": thread})).text
        await ending
        return [json.loads(line[6:]) for line in body.splitlines() if line]


@asynccontextmanager
async def cockpit(
    tmp_path: Path, sock_path: Path, provider: FakeProvider, **overrides: Any
) -> AsyncIterator[Page]:
    settings = {**SPAWN_PASSES, "web_password": "hunter2", "web_port": 0, **overrides}
    async with daemon(tmp_path, sock_path, provider, **settings) as (app, _, _ticks):
        assert app.web_server is not None
        transport = httpx.ASGITransport(app=app.web_server.app)
        async with httpx.AsyncClient(transport=transport, base_url="http://web") as web:
            login = await web.post("/login", data={"password": "hunter2"})
            web.cookies.update(login.cookies)
            yield Page(app, web)


async def test_a_subagents_row_is_live_and_stays_until_the_owners_next_message(
    tmp_path: Path, sock_path: Path
) -> None:
    hold = asyncio.Event()
    provider = FakeProvider([])
    spent = Usage(prompt_tokens=100, completion_tokens=5, cost=0.25)
    provider.route(SUB_PROMPT, [reply("findings: 42", usage=spent)], hold=hold)
    provider.route("NEXT", [text_turn("ok")])
    provider.route("from subagent", [text_turn("the answer is 42")])
    provider.route("SPAWN-IT", [spawn(), text_turn("spawned it")])
    async with cockpit(tmp_path, sock_path, provider) as page:
        await page.send("SPAWN-IT")
        [row] = await page.rows("working")
        assert row["id"].startswith(f"sub:{CHAT}:")
        assert (row["name"], row["task"]) == ("researcher", "dig into it")
        assert (row["model"], row["effort"]) == ("test-model", "medium")
        assert row["groups"] == ["full"]
        assert (row["outcome"], row["ended"], row["last_message"]) == (None,) * 3
        hold.set()
        [done] = await page.rows("finished")
        assert (done["tokens"], done["cost"]) == (105, 0.25)
        assert (done["outcome"], done["last_message"]) == ("finished", "findings: 42")
        assert done["ended"] >= done["started"] == row["started"]
        # One frame for each change, and none that says the same again.
        frames = page.of("subagents")
        assert all(a != b for a, b in zip(frames, frames[1:], strict=False))
        await until(lambda: len(page.of("tick")) == 2)  # the parent read the result
        await page.send("NEXT")
        await page.rows()


@pytest.mark.parametrize(
    ("agent", "same"),
    [("", True), ("tools: [read_file]", False), ("permission_groups: [full]", False)],
)
async def test_a_row_says_whether_its_run_has_its_chats_permissions(
    tmp_path: Path, sock_path: Path, agent: str, same: bool
) -> None:
    hold = asyncio.Event()
    provider = FakeProvider([])
    provider.route(SUB_PROMPT, [text_turn("done")], hold=hold)
    provider.route("SPAWN-IT", [spawn(), text_turn("spawned it")])
    async with cockpit(tmp_path, sock_path, provider) as page:
        (tmp_path / "agents/researcher.md").write_text(
            f"---\nname: researcher\ndescription: d\n{agent}\n---\n{SUB_PROMPT}\n"
        )
        await page.send("SPAWN-IT")
        [row] = await page.rows("working")
        assert row["same_as_chat"] is same


async def test_rows_are_in_start_order_and_one_without_a_slot_waits_its_turn(
    tmp_path: Path, sock_path: Path
) -> None:
    hold = asyncio.Event()
    provider = FakeProvider([])
    provider.route(SUB_PROMPT, [text_turn("one"), text_turn("two")], hold=hold)
    provider.route("from subagent", [text_turn("a"), text_turn("b")])
    provider.route(
        "SPAWN-TWO", [spawn("first"), spawn("second"), text_turn("spawned both")]
    )
    async with cockpit(
        tmp_path, sock_path, provider, subagents_max_concurrent=1
    ) as page:
        await page.send("SPAWN-TWO")
        rows = await page.rows("working", "queued")
        assert [r["task"] for r in rows] == ["first", "second"]
        opened = await page.opened()
        [frame] = [f for f in opened if f["type"] == "subagents"]
        assert frame["subagents"] == rows
        hold.set()


async def test_only_the_owner_can_cancel_and_only_a_subagent_of_that_chat(
    tmp_path: Path, sock_path: Path
) -> None:
    provider = FakeProvider([])
    provider.route(
        SUB_PROMPT,
        [tool_turn("send_msg", {"text": "which year?"}), text_turn("waiting")],
    )
    provider.route(
        "SPAWN-IT",
        [spawn(), text_turn("spawned it"), text_turn("noted"), text_turn("gone")],
    )
    async with cockpit(tmp_path, sock_path, provider) as page:
        await page.send("SPAWN-IT")
        [row] = await page.rows("asked")
        body = {"thread": CHAT, "id": row["id"]}
        cookies = dict(page.client.cookies)
        page.client.cookies.clear()
        refused = await page.client.post("/subagents/cancel", json=body)
        assert refused.status_code == 401
        page.client.cookies.update(cookies)
        other = {**body, "thread": "cli:a"}
        refused = await page.client.post("/subagents/cancel", json=other)
        assert refused.status_code == 404
        assert (await page.rows("asked"))[0]["id"] == row["id"]

        cancelled = await page.client.post("/subagents/cancel", json=body)
        assert cancelled.status_code == 200
        [gone] = await page.rows("cancelled")
        assert gone["outcome"] == "cancelled"
        again = await page.client.post("/subagents/cancel", json=body)
        assert again.status_code == 404


async def test_a_card_names_the_subagent_that_asked_and_its_row_needs_an_ok(
    tmp_path: Path, sock_path: Path
) -> None:
    provider = FakeProvider([])
    provider.route(
        SUB_PROMPT, [tool_turn("schedule", DAILY_CHECKIN), text_turn("asked for it")]
    )
    provider.route("SPAWN-IT", [spawn(), text_turn("spawned it"), text_turn("noted")])
    provider.route("approval_result", [text_turn("set up")])
    async with cockpit(
        tmp_path, sock_path, provider, gate_always_ask=("schedule",)
    ) as page:
        await page.send("SPAWN-IT")
        [row] = await page.rows("needs_ok")
        await page.latest("subagents", lambda f: f["subagents"][0]["outcome"])
        [card] = page.of("approval")
        assert card["subagent"] == {"id": row["id"], "name": "researcher"}
        replayed = [f for f in await page.opened() if f["type"] == "approval"]
        assert replayed[0]["subagent"] == card["subagent"]

        await page.client.post("/approve", json={"id": card["id"], "answer": "yes"})
        await page.rows("finished")


async def test_an_ended_run_past_the_cap_leaves_once_its_card_is_answered(
    tmp_path: Path, sock_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("chief.subagents.pool.ENDED_LISTED", 0)
    provider = FakeProvider([])
    provider.route(
        SUB_PROMPT, [tool_turn("schedule", DAILY_CHECKIN), text_turn("asked for it")]
    )
    provider.route("SPAWN-IT", [spawn(), text_turn("spawned it"), text_turn("noted")])
    provider.route("approval_result", [text_turn("set up")])
    async with cockpit(
        tmp_path, sock_path, provider, gate_always_ask=("schedule",)
    ) as page:
        await page.send("SPAWN-IT")
        await page.rows("needs_ok")
        await page.latest("subagents", lambda f: f["subagents"][0]["outcome"])
        [card] = page.of("approval")

        await page.client.post("/approve", json={"id": card["id"], "answer": "yes"})
        await page.rows()


def _room(frame: dict[str, Any]) -> dict[str, int]:
    return frame["room"] or {"used": 0, "limit": 0}


async def test_a_subagents_row_shows_the_effort_its_profile_asks_for(
    tmp_path: Path, sock_path: Path
) -> None:
    hold = asyncio.Event()
    provider = FakeProvider([])
    provider.route(SUB_PROMPT, [reply("found")], hold=hold)
    provider.route("from subagent", [text_turn("noted")])
    provider.route("SPAWN-IT", [spawn(model="Deep"), text_turn("spawned it")])
    profiles = {
        "Everyday": ProfileSpec("test-model", "low"),
        "Deep": ProfileSpec("deep/model", "high"),
    }
    async with cockpit(
        tmp_path,
        sock_path,
        provider,
        model_profiles=profiles,
        default_profile="Everyday",
    ) as page:
        await page.send("SPAWN-IT")
        [row] = await page.rows("working")
        assert (row["model"], row["effort"]) == ("deep/model", "high")
        hold.set()


TINY: dict[str, Any] = {
    "provider_aliases": {"tiny": AliasSpec("default", "vendor/tiny", effort="off")},
    "compaction_windows": {"tiny": 100},
}


async def test_opening_a_new_chat_says_its_models_and_no_room(
    tmp_path: Path, sock_path: Path
) -> None:
    async with cockpit(tmp_path, sock_path, FakeProvider([]), **TINY) as page:
        [new] = [f for f in await page.opened("web:new") if f["type"] == "composer"]
        assert new == {
            "type": "composer",
            "thread": "web:new",
            "profile": None,
            "profiles": ["Everyday"],
            "default_profile": "Everyday",
            "profile_effort": None,
            "profile_limit": None,
            "autocompact": None,
            "model": None,
            "default_model": "test-model",
            "running": "test-model",
            "spent": False,
            "effort": None,
            "effort_now": "medium",
            "effort_source": "built-in",
            "effort_sent": True,
            "models": [
                {"name": "test-model", "effort": True, "fits": True},
                {"name": "tiny", "effort": False, "fits": True},
            ],
            "room": None,
            "finished": False,
        }
        assert await page.app.store.channel("web:new") is None  # opening made none


async def test_a_reply_and_each_change_send_the_composer_again(
    tmp_path: Path, sock_path: Path
) -> None:
    provider = FakeProvider([text_turn("hello")])
    async with cockpit(tmp_path, sock_path, provider, **TINY) as page:
        await page.send("hi")
        after = await page.latest("composer", lambda f: _room(f)["used"])
        # The default window's 95%, as the shipped 300k is more than that.
        assert after["room"]["limit"] == 57_000
        assert [m["fits"] for m in after["models"]] == [True, False]

        await page.post("/settings/effort", effort="high")
        await page.latest("composer", lambda f: f["effort"] == "high")
        await page.post("/settings/model", model="tiny")
        own = await page.latest("composer", lambda f: f["model"] == "tiny")
        assert (own["running"], own["effort_sent"]) == ("tiny", False)
        await page.post("/settings/model", model="")
        await page.post("/settings/autocompact", limit="20k")
        await page.latest("composer", lambda f: _room(f)["limit"] == 20_000)
        page.app.manager.change_default_profile(model="vendor/new")
        await page.latest("composer", lambda f: f["default_model"] == "vendor/new")
        await page.post("/settings/effort", effort="")
        page.app.manager.change_default_profile(effort="low")
        await page.latest("composer", lambda f: f["effort_now"] == "low")
        await page.send("/clear")
        await page.latest("composer", lambda f: f["room"] is None)
        frames = page.of("composer")
        assert all(a != b for a, b in zip(frames, frames[1:], strict=False))


async def test_a_refused_effort_and_a_spent_budget_reach_the_page(
    tmp_path: Path, sock_path: Path
) -> None:
    provider = FakeProvider(
        [reply("ok", rejected_effort="high", usage=Usage(cost=1.0))]
    )
    models = {"default": "test-model", "downgrade": "cheap/model"}
    async with cockpit(
        tmp_path, sock_path, provider, models=models, budget_cap_usd=0.5
    ) as page:
        await page.app.store.ensure_session(CHAT, "web")
        await page.post("/settings/effort", effort="high")
        await page.latest("composer", lambda f: f["effort"] == "high")
        await page.send("hi")
        spent = await page.latest("composer", lambda f: f["spent"])
        assert (spent["effort"], spent["model"]) == (None, None)
        assert spent["running"] == "cheap/model"


async def test_shorten_now_answers_the_page_that_asked(
    tmp_path: Path, sock_path: Path
) -> None:
    provider = FakeProvider([text_turn("hello")])
    async with cockpit(tmp_path, sock_path, provider) as page:
        await page.app.store.ensure_session(CHAT, "web")
        nothing = await page.post("/settings/compact")
        assert (nothing.status_code, nothing.text) == (200, "nothing to compact")

        provider.gate = asyncio.Event()
        await page.send("hi")
        await provider.entered.wait()
        busy = await page.post("/settings/compact")
        assert (busy.status_code, "mid-turn" in busy.text) == (409, True)
        provider.gate.set()
        await page.latest("composer", lambda f: _room(f)["used"])


async def test_a_profile_is_picked_and_what_a_chat_changed_is_undone(
    tmp_path: Path, sock_path: Path
) -> None:
    profiles = {
        "Everyday": ProfileSpec("test-model"),
        "Deep": ProfileSpec("big", "high", 30_000),
    }
    async with cockpit(
        tmp_path,
        sock_path,
        FakeProvider([]),
        model_profiles=profiles,
        default_profile="Everyday",
        provider_aliases={"big": AliasSpec("proxy", "b")},
        compaction_windows={"big": 1_000_000},
    ) as page:
        shared = {"profiles": ["Everyday", "Deep"], "default_profile": "Everyday"}
        [first] = [f for f in await page.opened() if f["type"] == "composer"]
        assert first.items() >= {**shared, "profile": None, "autocompact": None}.items()

        assert (await page.post("/settings/profile", profile="Deep")).is_success
        await page.post("/settings/effort", effort="low")
        frame = await page.latest("composer", lambda f: f["effort"] == "low")
        assert (
            frame.items()
            >= {
                **shared,
                "profile": "Deep",
                "profile_effort": "high",
                "profile_limit": "30k",
            }.items()
        )
        shown = (await page.client.get("/settings", params={"thread": CHAT})).json()
        assert shown.items() >= {**shared, "profile": "Deep", "effort": "low"}.items()
        assert (shown["default_model"], shown["window"]) == ("big", 1_000_000)

        assert (await page.post("/settings/undo")).is_success
        await page.latest("composer", lambda f: f["effort"] is None)
        assert page.app.manager.files.profile(CHAT) == "Deep"

        await page.post("/settings/profile", profile="", model="big")
        await page.latest("composer", lambda f: f["model"] == "big")
        assert page.app.manager.files.profile(CHAT) is None

        refused = await page.post("/settings/profile", profile="Nope")
        assert (refused.status_code, "Nope" in refused.text) == (409, True)
        refused = await page.post("/settings/profile", profile="", model="no such")
        assert refused.status_code == 409
        assert page.app.manager.files.model(CHAT) == "big"


async def test_a_chat_whose_own_model_is_gone_reads_alike_in_panel_and_box(
    tmp_path: Path, sock_path: Path
) -> None:
    async with cockpit(
        tmp_path,
        sock_path,
        FakeProvider([]),
        model_profiles={"Everyday": ProfileSpec("test-model")},
        default_profile="Everyday",
        provider_aliases={"big": AliasSpec("proxy", "b")},
    ) as page:
        await page.opened()
        assert (await page.post("/settings/model", model="big")).is_success
        await page.latest("composer", lambda f: f["model"] == "big")

        manager = page.app.manager
        manager.defaults.names.update({})
        manager.retuned()
        frame = await page.latest("composer", lambda f: f["model"] is None)
        shown = (await page.client.get("/settings", params={"thread": CHAT})).json()
        for key in ("model", "default_model", "profile", "effort", "autocompact"):
            assert shown[key] == frame[key], key
        # Kept for when the alias is back.
        assert manager.files.model(CHAT) == "big"


async def test_the_context_split_is_asked_for_and_reads_only(
    tmp_path: Path, sock_path: Path
) -> None:
    provider = FakeProvider([text_turn("hello")])
    async with cockpit(tmp_path, sock_path, provider) as page:

        async def split(thread: str) -> Any:
            response = await page.client.get("/context", params={"thread": thread})
            assert response.status_code == 200
            return response.json()["parts"]

        assert await split("web:new") is None
        assert await page.app.store.channel("web:new") is None  # asking made none

        await page.send("hi")
        await page.latest("composer", lambda f: _room(f)["used"])
        parts = await split(CHAT)
        assert {"prompt", "tools", "people", "replies"} <= set(parts)
        assert all("parts" not in f for f in page.of("composer"))
        assert len(provider.calls) == 1
