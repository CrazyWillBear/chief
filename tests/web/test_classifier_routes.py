"""The classifier settings page's routes: owner only, and each refusal's answer."""

from pathlib import Path

import httpx
import pytest
from sqlalchemy.ext.asyncio import AsyncEngine

from tests.web.test_web import WebParts, build_app, login

TRIP = "Does the message mention a trip?"
CHANGES = ("preview", "save", "restore", "keep", "seen", "create", "delete")


@pytest.fixture
def web(engine: AsyncEngine, tmp_path: Path) -> WebParts:
    (tmp_path / "classifiers").mkdir()
    return build_app(engine, root=tmp_path)[1]


async def version_of(client: httpx.AsyncClient, file: str) -> str:
    state = (await client.get("/classifiers")).json()
    version: str = next(
        row["version"] for row in state["classifiers"] if row["file"] == file
    )
    return version


async def make_trip(client: httpx.AsyncClient) -> None:
    body = {"name": "trip-check", "question": TRIP, "answers": ["TRIP", "NONE"]}
    response = await client.post(
        "/classifiers/create", json={**body, "yes": "TRIP", "model": ""}
    )
    assert response.status_code == 200


async def test_every_route_needs_the_owner(web: WebParts) -> None:
    client, *_ = web
    assert (await client.get("/classifiers")).status_code == 401
    for action in CHANGES:
        response = await client.post(f"/classifiers/{action}", json={})
        assert response.status_code == 401, action


async def test_the_page_state_is_read_for_the_owner(web: WebParts) -> None:
    client, *_ = web
    await login(client)
    state = (await client.get("/classifiers")).json()
    assert "config_version" in state and "classifiers" in state


async def test_a_body_that_is_not_an_object_is_400(web: WebParts) -> None:
    client, *_ = web
    await login(client)
    for action in CHANGES:
        response = await client.post(f"/classifiers/{action}", json=["no"])
        assert response.status_code == 400, action


async def test_a_draft_or_field_of_the_wrong_type_is_400(web: WebParts) -> None:
    client, *_ = web
    await login(client)
    draft = await client.post(
        "/classifiers/save", json={"config_version": "x", "judge": 5}
    )
    field = await client.post("/classifiers/restore", json={"file": 3, "version": ""})
    assert (draft.status_code, field.status_code) == (400, 400)


async def test_a_stale_version_or_an_unlisted_file_is_409(web: WebParts) -> None:
    client, *_ = web
    await login(client)
    stale = await client.post(
        "/classifiers/save", json={"config_version": "stale", "classifiers": {}}
    )
    unlisted = await client.post(
        "/classifiers/restore", json={"file": "../config.yaml", "version": ""}
    )
    assert (stale.status_code, unlisted.status_code) == (409, 409)
    assert "changed since you started editing" in stale.text
    assert "isn't one the page lists" in unlisted.text


async def test_deleting_a_used_classifier_asks_then_deletes_its_watch(
    web: WebParts, tmp_path: Path
) -> None:
    client, _, monitors, *_ = web
    await login(client)
    await make_trip(client)
    watch = await monitors.create(
        description="when a trip comes up",
        watch_channel="ch",
        wake_channel="ch",
        wake_thread="t",
        predicate={
            "kind": "classifier",
            "classifier": "trip-check",
            "fire_label": "TRIP",
        },
    )
    body = {
        "file": "trip-check.md",
        "version": await version_of(client, "trip-check.md"),
    }
    asked = await client.post("/classifiers/delete", json=body)
    assert asked.status_code == 200 and f"#{watch}" in asked.text
    assert (tmp_path / "classifiers" / "trip-check.md").is_file()
    assert [row.id for row in await monitors.list_monitors()] == [watch]

    done = await client.post("/classifiers/delete", json={**body, "agreed": asked.text})
    assert done.status_code == 200
    assert not (tmp_path / "classifiers" / "trip-check.md").exists()
    assert await monitors.list_monitors() == []


async def test_a_stale_delete_that_is_agreed_keeps_the_watch(web: WebParts) -> None:
    client, _, monitors, *_ = web
    await login(client)
    await make_trip(client)
    await monitors.create(
        description="when a trip comes up",
        watch_channel="ch",
        wake_channel="ch",
        wake_thread="t",
        predicate={
            "kind": "classifier",
            "classifier": "trip-check",
            "fire_label": "TRIP",
        },
    )
    body = {"file": "trip-check.md", "version": "old"}
    asked = await client.post("/classifiers/delete", json=body)
    refused = await client.post(
        "/classifiers/delete", json={**body, "agreed": asked.text}
    )
    assert refused.status_code == 409
    assert len(await monitors.list_monitors()) == 1


async def test_a_preview_names_the_watches_an_edit_touches(web: WebParts) -> None:
    client, _, monitors, *_ = web
    await login(client)
    await make_trip(client)
    await monitors.create(
        description="when a trip comes up",
        watch_channel="ch",
        wake_channel="ch",
        wake_thread="t",
        predicate={"kind": "classifier", "classifier": "trip-check"},
    )
    state = (await client.get("/classifiers")).json()
    change = {
        "version": await version_of(client, "trip-check.md"),
        "body": "Is it a journey?",
    }
    preview = await client.post(
        "/classifiers/preview",
        json={
            "config_version": state["config_version"],
            "classifiers": {"trip-check.md": change},
        },
    )
    assert "when a trip comes up" in preview.json()["changes"][0]
