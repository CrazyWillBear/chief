"""What a web delete names before the owner confirms: the ``GET /delete`` route."""

import pytest

from chief.cron.service import CronService
from chief.persistence.chat_schedules import SCHEDULES_CHANGED
from tests.web.test_web import WebParts, login, web

__all__ = ["web"]  # the fixture, imported for these tests


async def _schedule(cron: CronService, thread: str) -> None:
    await cron.create(
        description="digest",
        spec="@every 60",
        wake_channel="web",
        wake_thread=thread,
        prompt="p",
    )


async def test_naming_schedules_needs_the_owners_login(web: WebParts) -> None:
    client, *_ = web
    assert (await client.get("/delete", params={"thread": "web:a"})).status_code == 401


async def test_a_delete_names_the_schedules_of_the_chats_it_would_take(
    web: WebParts, cron: CronService
) -> None:
    client, _, _, store, _, _, _ = web
    await login(client)
    await store.ensure_session("web:a", "web")
    await store.ensure_session("web:b", "web")
    await _schedule(cron, "web:a")
    reply = await client.get(
        "/delete", params=[("thread", "web:a"), ("thread", "web:b")]
    )
    assert reply.status_code == 200
    named = reply.json()
    assert named["wakes"].startswith("web:a's schedules end with it:\n#")
    assert named["commands"] == ""
    assert "web:b" not in named["wakes"]


async def test_a_command_is_named_apart_from_the_schedules_that_wake_the_chat(
    web: WebParts, cron: CronService
) -> None:
    client, _, _, store, _, _, _ = web
    await login(client)
    await store.ensure_session("web:a", "web")
    await cron.create(
        description="backup",
        spec="@every 60",
        wake_channel="web",
        wake_thread="web:a",
        command="ls",
    )
    named = (await client.get("/delete", params={"thread": "web:a"})).json()
    assert named["wakes"] == ""
    assert named["commands"].startswith("web:a's scheduled commands:\n#")


async def test_a_chat_without_schedules_names_none(web: WebParts) -> None:
    client, _, _, store, _, _, _ = web
    await login(client)
    await store.ensure_session("web:a", "web")
    reply = await client.get("/delete", params={"thread": "web:a"})
    assert reply.json() == {"wakes": "", "commands": "", "ids": {}}


async def test_no_chat_named_names_none(web: WebParts) -> None:
    client, *_ = web
    await login(client)
    named = (await client.get("/delete")).json()
    assert named == {"wakes": "", "commands": "", "ids": {}}


async def test_more_than_three_schedules_are_counted_not_listed(
    web: WebParts, cron: CronService
) -> None:
    client, _, _, store, _, _, _ = web
    await login(client)
    await store.ensure_session("web:a", "web")
    for _ in range(4):
        await _schedule(cron, "web:a")
    named = (await client.get("/delete", params={"thread": "web:a"})).json()
    assert named["wakes"].endswith("and 1 more")


async def test_a_delete_is_refused_when_a_schedule_was_added_since_it_was_shown(
    web: WebParts, cron: CronService
) -> None:
    client, _, _, store, _, _, _ = web
    await login(client)
    await store.ensure_session("web:a", "web")
    await _schedule(cron, "web:a")
    shown = (await client.get("/delete", params={"thread": "web:a"})).json()["ids"]
    await _schedule(cron, "web:a")

    refused = await client.post("/delete", json={"thread": "web:a", "schedules": shown})
    assert (refused.status_code, refused.text) == (409, SCHEDULES_CHANGED)
    assert await store.channel("web:a") == "web"
    assert len(await cron.list_enabled()) == 2

    now = (await client.get("/delete", params={"thread": "web:a"})).json()["ids"]
    assert len(now["web:a"]) == 2
    done = await client.post("/delete", json={"thread": "web:a", "schedules": now})
    assert done.status_code == 200
    assert await cron.list_enabled() == []


async def test_a_delete_is_refused_when_a_shown_id_went_to_a_new_schedule(
    web: WebParts, cron: CronService
) -> None:
    client, _, _, store, _, _, _ = web
    await login(client)
    await store.ensure_session("web:a", "web")

    async def add(command: str) -> int:
        return await cron.create(
            description="backup",
            spec="@every 60",
            wake_channel="web",
            wake_thread="web:a",
            command=command,
        )

    old = await add("ls")
    shown = (await client.get("/delete", params={"thread": "web:a"})).json()["ids"]
    await cron.delete(old)
    assert await add("rm notes") == old  # sqlite hands the id out again

    refused = await client.post("/delete", json={"thread": "web:a", "schedules": shown})
    assert (refused.status_code, refused.text) == (409, SCHEDULES_CHANGED)
    assert await store.channel("web:a") == "web"
    assert [row.command for row in await cron.list_enabled()] == ["rm notes"]


@pytest.mark.parametrize("schedules", [None, 7, ["x"], {"web:a": 1}, {"web:a": [{}]}])
async def test_a_delete_that_names_no_readable_schedules_ends_none(
    web: WebParts, cron: CronService, schedules: object
) -> None:
    client, _, _, store, _, _, _ = web
    await login(client)
    await store.ensure_session("web:a", "web")
    await _schedule(cron, "web:a")
    body = {"thread": "web:a", "schedules": schedules}
    assert (await client.post("/delete", json=body)).status_code == 409
    assert len(await cron.list_enabled()) == 1
