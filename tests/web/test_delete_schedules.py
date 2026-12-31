"""What a web delete names before the owner confirms: the ``GET /delete`` route."""

from chief.cron.service import CronService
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
    schedules = reply.json()["schedules"]
    assert schedules.startswith("web:a's schedules end with it:\n#")
    assert "web:b" not in schedules


async def test_a_chat_without_schedules_names_none(web: WebParts) -> None:
    client, _, _, store, _, _, _ = web
    await login(client)
    await store.ensure_session("web:a", "web")
    reply = await client.get("/delete", params={"thread": "web:a"})
    assert reply.json() == {"schedules": ""}


async def test_no_chat_named_names_none(web: WebParts) -> None:
    client, *_ = web
    await login(client)
    assert (await client.get("/delete")).json() == {"schedules": ""}


async def test_more_than_three_schedules_are_counted_not_listed(
    web: WebParts, cron: CronService
) -> None:
    client, _, _, store, _, _, _ = web
    await login(client)
    await store.ensure_session("web:a", "web")
    for _ in range(4):
        await _schedule(cron, "web:a")
    schedules = (await client.get("/delete", params={"thread": "web:a"})).json()
    assert schedules["schedules"].endswith("and 1 more")
