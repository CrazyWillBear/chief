"""The Settings page's General tab: the default model, effort and chat length."""

from pathlib import Path
from typing import Any

import httpx
import pytest
from starlette.applications import Starlette

from chief.agent.compaction import DEFAULT_RATIO
from chief.agent.manager import SessionManager
from chief.autocompact_command import AutocompactCommand
from chief.config import AliasSpec, load_config
from chief.model_settings import ModelSettings
from chief.persistence.store import MessageStore
from chief.web.general_routes import build_general_routes
from tests.test_autocompact_command import home, manager_for

__all__ = ["home"]  # fixture

Page = tuple[httpx.AsyncClient, SessionManager]


def _page(
    store: MessageStore,
    home: Path,
    aliases: dict[str, AliasSpec] | None = None,
    ratio: float = DEFAULT_RATIO,
) -> Page:
    """The routes over a manager whose default model is ``m``, and a client."""
    manager = manager_for(store, home, ratio=ratio)
    aliases = {"haiku": AliasSpec("proxy", "x", effort="low")} | (aliases or {})
    models = ModelSettings(manager, frozenset(aliases), aliases)
    routes = build_general_routes(manager, models, AutocompactCommand(manager))
    transport = httpx.ASGITransport(app=Starlette(routes=routes))
    return httpx.AsyncClient(transport=transport, base_url="http://web"), manager


async def _read(page: Page) -> dict[str, Any]:
    body: dict[str, Any] = (await page[0].get("/general")).json()
    return body


async def _chat(page: Page, thread: str) -> dict[str, Any]:
    params = {"thread": thread}
    body: dict[str, Any] = (await page[0].get("/general/chat", params=params)).json()
    return body


async def test_the_tab_shows_each_default_and_how_many_chats_follow_it(
    store: MessageStore, home: Path
) -> None:
    page = _page(store, home)
    _, manager = page
    await manager.get_or_create("web:plain", "web")
    await manager.set_effort("web:thinks", "web", "xhigh")
    await manager.set_model("web:same", "web", "m")  # its own, but the default one
    await manager.set_model("web:quick", "web", "haiku")
    await manager.set_autocompact("web:quick", "web", 100_000)

    assert await _read(page) == {
        "chats": 4,
        "model": {"value": "m", "known": ["haiku", "m"], "followers": 2},
        "effort": {
            "value": "default",
            "now": "medium",
            "source": "built-in",
            "sent": True,
            "followers": 2,
        },
        "limit": {"value": "", "unset": "300k tokens", "followers": 3},
    }


async def test_saving_the_model_and_effort_applies_and_persists(
    store: MessageStore, home: Path
) -> None:
    page = _page(store, home)
    client, manager = page

    saved = await client.post("/general/model", json={"model": "haiku"})
    assert (saved.status_code, saved.text) == (200, "")
    saved = await client.post("/general/effort", json={"effort": "high"})
    assert (saved.status_code, saved.text) == (200, "")

    config = load_config(home / "config.yaml")
    assert (config.default_model, config.default_effort) == ("haiku", "high")
    assert manager.default_model == "haiku"
    body = await _read(page)
    assert body["model"]["value"] == "haiku"
    assert (body["effort"]["value"], body["effort"]["now"]) == ("high", "high")

    await client.post("/general/effort", json={"effort": "default"})
    assert load_config(home / "config.yaml").default_effort is None
    assert (await _read(page))["effort"]["now"] == "low"  # what haiku's alias says


@pytest.mark.parametrize(
    ("typed", "saved", "shown"),
    [("150k", 150_000, "150k"), ("40%", 0.4, "40%"), ("123456", 123_456, "123456")],
)
async def test_the_limit_is_saved_as_typed_and_emptied_to_clear_it(
    store: MessageStore, home: Path, typed: str, saved: float, shown: str
) -> None:
    page = _page(store, home)
    client, _ = page

    reply = await client.post("/general/limit", json={"limit": typed})
    assert (reply.status_code, reply.text) == (200, "")
    assert load_config(home / "config.yaml").compaction_limit == saved
    assert (await _read(page))["limit"]["value"] == shown

    await client.post("/general/limit", json={"limit": " "})
    assert load_config(home / "config.yaml").compaction_limit == 0
    assert (await _read(page))["limit"]["value"] == ""


async def test_without_a_limit_a_chosen_ratio_is_what_applies(
    store: MessageStore, home: Path
) -> None:
    limit = (await _read(_page(store, home, ratio=0.6)))["limit"]
    assert (limit["value"], limit["unset"]) == ("", "60% of the window")


@pytest.mark.parametrize(
    ("setting", "value", "reason"),
    [
        ("model", "sonet", "unknown model 'sonet'"),
        ("model", "", "model name is empty"),
        ("effort", "very high", "an effort is one word"),
        ("effort", "", "an effort is one word"),
        ("limit", "lots", "Use an amount like 100k"),
        ("limit", "1k", "the smallest limit that works for Main is"),
    ],
)
async def test_a_refused_change_says_why_and_changes_nothing(
    store: MessageStore, home: Path, setting: str, value: str, reason: str
) -> None:
    page = _page(store, home)
    before = await _read(page)

    reply = await page[0].post(f"/general/{setting}", json={setting: value})

    assert (reply.status_code, reply.text[: len(reason)]) == (409, reason)
    after = await _read(page)
    assert [after[key]["value"] for key in ("model", "effort", "limit")] == [
        before[key]["value"] for key in ("model", "effort", "limit")
    ]
    assert not (home / "config.yaml").exists()


async def test_a_refused_default_effort_is_still_shown_as_it_is_set(
    store: MessageStore, home: Path
) -> None:
    page = _page(store, home)
    client, manager = page
    await client.post("/general/effort", json={"effort": "xhigh"})
    manager.defaults.refused("m", "xhigh")
    effort = (await _read(page))["effort"]
    assert (effort["value"], effort["now"]) == ("xhigh", "medium")

    await client.post("/general/model", json={"model": "haiku"})
    effort = (await _read(page))["effort"]
    assert (effort["value"], effort["now"]) == ("xhigh", "xhigh")
    assert load_config(home / "config.yaml").default_effort == "xhigh"


async def test_a_default_model_without_effort_levels_is_said_to_be_sent_none(
    store: MessageStore, home: Path
) -> None:
    page = _page(store, home, {"m": AliasSpec("proxy", "x", effort="off")})
    await page[0].post("/general/effort", json={"effort": "high"})
    effort = (await _read(page))["effort"]
    assert (effort["value"], effort["sent"]) == ("high", False)


async def test_a_chat_says_what_it_runs_on_and_whether_that_is_the_default(
    store: MessageStore, home: Path
) -> None:
    page = _page(store, home)
    _, manager = page
    manager.defaults.effort = "high"
    await manager.get_or_create("web:plain", "web")
    await manager.set_model("web:quick", "web", "haiku")
    await store.ensure_session("web:asleep", "web")  # not loaded: its file says it
    manager.files.set("web:asleep", "effort", "low")

    runs = {"model": "m", "follows": True, "sent": True}
    assert await _chat(page, "web:plain") == {
        **runs,
        "effort": "high",
        "source": "default",
    }
    assert await _chat(page, "web:asleep") == {
        **runs,
        "effort": "low",
        "source": "chat",
    }
    assert await _chat(page, "web:quick") == {
        "model": "haiku",
        "follows": False,
        "effort": "low",
        "source": "config",
        "sent": True,
    }
    unknown = await page[0].get("/general/chat", params={"thread": "web:x"})
    assert unknown.status_code == 404
