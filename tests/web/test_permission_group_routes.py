"""The Permission groups page's routes: who may call them, and what they answer."""

from functools import partial
from pathlib import Path
from typing import Any

import httpx
import pytest
from sqlalchemy.ext.asyncio import AsyncEngine

from chief.config import load_raw
from chief.persistence.session_files import SessionFiles
from chief.policy import owner_audience
from tests.web.test_web import WebParts, build_app, login

OWNER = "+15550009999"
STRANGER = "+15559990000"
NEW = {"name": "mine", "allow": ["read_file"], "deny": [], "color": "teal"}


@pytest.fixture
async def web(engine: AsyncEngine, tmp_path: Path) -> WebParts:
    parts = build_app(
        engine,
        files=SessionFiles(tmp_path / "sessions"),
        audience=partial(owner_audience, owner_handles=(OWNER,)),
        root=tmp_path,
    )[1]
    (tmp_path / "config.yaml").write_text("web_port: 9000\n")
    await parts[3].ensure_session("web:a", "web")
    await parts[3].ensure_session(STRANGER, "imessage")
    await login(parts[0])
    return parts


async def _post(web: WebParts, action: str, body: object) -> httpx.Response:
    return await web[0].post(f"/permission-groups/{action}", json=body)


async def _groups(web: WebParts) -> dict[str, dict[str, Any]]:
    body = (await web[0].get("/permission-groups")).json()
    return {group["name"]: group for group in body["groups"]}


async def test_every_route_requires_sign_in(web: WebParts, tmp_path: Path) -> None:
    web[0].cookies.clear()

    assert (await web[0].get("/permission-groups")).status_code == 401
    for action in ("place", "save", "delete", "order"):
        assert (await _post(web, action, NEW)).status_code == 401
    assert load_raw(tmp_path / "config.yaml") == {"web_port": 9000}


async def test_the_page_says_which_chats_use_a_group(web: WebParts) -> None:
    groups = await _groups(web)

    assert groups["full"]["chats"] == ["web:a"]
    assert groups["texting"]["chats"] == [STRANGER]


async def test_a_group_is_placed_made_moved_and_deleted(
    web: WebParts, tmp_path: Path
) -> None:
    placed = await _post(web, "place", NEW)
    made = await _post(web, "save", NEW)
    assert (made.status_code, made.text) == (200, "")
    names = list(await _groups(web))
    assert names[names.index("mine") + 1] == placed.json()["above"]

    moved = ["mine", *(name for name in names if name != "mine")]
    assert (await _post(web, "order", {"names": moved})).status_code == 200
    assert list(await _groups(web)) == moved

    assert (await _post(web, "delete", {"name": "mine"})).status_code == 200
    assert "mine" not in await _groups(web)
    assert "tool_profiles" not in load_raw(tmp_path / "config.yaml")


async def test_a_change_that_reaches_other_people_asks_first(web: WebParts) -> None:
    await _post(web, "save", NEW)
    web[4].files.set_tools_list(STRANGER, ["mine"])
    before = {
        "allow": ["read_file"],
        "deny": [],
        "permissions": {"chats": None, "internet": None},
    }
    change = {**NEW, "was": "mine", "before": before, "allow": ["shell"]}

    asked = await _post(web, "save", change)
    assert asked.status_code == 200 and STRANGER in asked.text
    assert (await _groups(web))["mine"]["allow"] == ["read_file"]

    assert (await _post(web, "save", {**change, "agreed": True})).status_code == 400
    again = await _post(web, "save", {**change, "agreed": "yes"})
    assert again.text == asked.text
    assert (await _post(web, "save", {**change, "agreed": asked.text})).text == ""
    assert (await _groups(web))["mine"]["allow"] == ["shell"]


async def test_a_refusal_is_a_409_with_its_reason(web: WebParts) -> None:
    refused = await _post(web, "save", {**NEW, "name": "Full"})
    assert (refused.status_code, refused.text) == (
        409,
        "There is already a group named full.",
    )


@pytest.mark.parametrize(
    ("action", "body"),
    [
        ("save", [1]),
        ("save", {**NEW, "allow": "shell"}),
        ("save", {**NEW, "name": 4}),
        ("save", {**NEW, "was": "basic"}),
        ("save", {**NEW, "was": "basic", "before": {"allow": [1], "deny": []}}),
        ("order", {}),
        ("place", {"allow": []}),
    ],
)
async def test_a_malformed_body_is_a_400(
    web: WebParts, action: str, body: object
) -> None:
    assert (await _post(web, action, body)).status_code == 400


async def test_a_body_that_is_not_json_is_a_400(web: WebParts) -> None:
    headers = {"content-type": "application/json"}
    sent = await web[0].post("/permission-groups/save", content=b"{", headers=headers)
    assert sent.status_code == 400
