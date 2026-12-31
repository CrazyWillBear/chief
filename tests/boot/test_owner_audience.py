"""The non-owner output rule, end to end through build_app (PRD #308).

No turn in a thread whose surface reaches a non-owner auto-sends anything on
that surface — final text, notices, error replies, deltas, announcements or
approval cards — whoever triggered it. Cards go to the cockpit plus a pointer
on the owner's primary surface, and only the owner can answer them.
"""

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import httpx

from chief.adapters.base import Message
from chief.boot.app import App, build_app
from chief.entrypoint import report_restart
from chief.persistence.session_dirs import session_dir
from chief.persistence.session_files import SETTINGS_FILE
from chief.provider.images import NOTICE_KEY
from chief.restart.notice import RestartNotice, write_restart_notice
from chief.web.view import render_transcript
from tests.boot.test_app import boot, make_config, shutdown
from tests.fakes import CapturingAdapter, FakeProvider, text_turn, tool_turn
from tests.squads.test_held_calls import eventually

STRANGER = "+15559990000"
OWNER_HANDLE = "+15550000001"
Frame = dict[str, Any]


@asynccontextmanager
async def running(
    tmp_path: Path, sock_path: Path, provider: FakeProvider, **overrides: Any
) -> AsyncIterator[tuple[App, CapturingAdapter, CapturingAdapter]]:
    """A booted daemon with a captured iMessage device and a captured web
    surface (the primary target when iMessage isn't enabled)."""
    config = make_config(
        tmp_path,
        sock_path,
        imessage_owner_handles=(OWNER_HANDLE,),
        web_password="hunter2",
        web_port=0,  # the kernel picks one: no test dials it
        **overrides,
    )
    app, streams = await boot(config, provider)
    device = CapturingAdapter("imessage")
    web = CapturingAdapter("web")
    app.dispatcher.register(device)
    app.dispatcher.register(web)
    await app.store.ensure_session(STRANGER, "imessage")
    try:
        yield app, device, web
    finally:
        await shutdown(app, streams)


async def next_frame(queue: asyncio.Queue[Frame], kind: str, thread: str) -> Frame:
    while True:
        frame = await asyncio.wait_for(queue.get(), timeout=5)
        if frame["type"] == kind and frame.get("thread") == thread:
            return frame


def wake(thread: str, text: str = "wake up") -> Message:
    return Message(channel="imessage", sender="system", thread_key=thread, text=text)


async def _texts(app: App, thread: str) -> list[str]:
    return [str(m["content"]) for m in await app.store.load(thread) if m.get("content")]


async def assistant_texts(app: App, thread: str) -> list[str]:
    return [
        str(m["content"])
        for m in await app.store.load(thread)
        if m["role"] == "assistant" and m.get("content")
    ]


async def test_system_wake_into_a_stranger_thread_sends_nothing(
    tmp_path: Path, sock_path: Path
) -> None:
    # A monitor/peer-shaped wake that runs an announced tool and replies: the
    # stranger's surface gets no announcement, no deltas, no final text.
    provider = FakeProvider(
        [
            tool_turn("read_file", {"path": "packages/build-imessage/manifest.yaml"}),
            text_turn("noted, nothing to do"),
        ]
    )
    async with running(tmp_path, sock_path, provider) as (app, device, _web):
        ticks = app.hub.listen()
        await app.dispatcher.handle(wake(STRANGER))
        await next_frame(ticks, "tick", STRANGER)
        assert device.sent == []
        assert device.deltas == []
        assert await assistant_texts(app, STRANGER) == ["noted, nothing to do"]


async def test_failed_turn_in_a_stranger_thread_sends_no_error(
    tmp_path: Path, sock_path: Path
) -> None:
    async with running(tmp_path, sock_path, FakeProvider([])) as (app, device, _w):
        ticks = app.hub.listen()
        await app.dispatcher.handle(wake(STRANGER))
        await next_frame(ticks, "tick", STRANGER)
        assert device.sent == []


async def test_cron_wake_into_a_stranger_thread_sends_nothing(
    tmp_path: Path, sock_path: Path
) -> None:
    config = make_config(tmp_path, sock_path, imessage_owner_handles=(OWNER_HANDLE,))
    app = await build_app(config, provider=FakeProvider([text_turn("hi there")]))
    device = CapturingAdapter("imessage")
    app.dispatcher.register(device)
    await app.store.ensure_session(STRANGER, "imessage")
    schedule_id = await app.cron_service.create(
        description="nudge",
        spec="@every 0.05",
        wake_channel="imessage",
        wake_thread=STRANGER,
        prompt="say hi",
    )
    ticks = app.hub.listen()
    await app.start()
    streams = await asyncio.open_unix_connection(str(config.socket_path))
    try:
        await next_frame(ticks, "tick", STRANGER)
        await app.cron_service.delete(schedule_id)
        assert device.sent == []
        assert "hi there" in await assistant_texts(app, STRANGER)
    finally:
        await shutdown(app, streams)


async def test_a_guard_notice_is_recorded_on_the_owners_thread(
    tmp_path: Path, sock_path: Path
) -> None:
    config = make_config(tmp_path, sock_path, imessage_owner_handles=(OWNER_HANDLE,))
    app = await build_app(config, provider=FakeProvider([text_turn("ok")]))
    await app.store.ensure_session("web:briefs", "web")
    await app.store.set_shielded("web:briefs", True)
    await app.cron_service.create(
        description="brief",
        spec="@every 0.05",
        wake_channel="web",
        wake_thread="web:briefs",
        prompt="say hi",
        fresh=True,
    )
    await app.start()
    streams = await asyncio.open_unix_connection(str(config.socket_path))
    try:
        notice = "schedule #1 ran without clearing web:briefs: it is guarded."
        async with asyncio.timeout(5):
            while notice not in await assistant_texts(app, "web:main"):
                await asyncio.sleep(0.01)
    finally:
        await shutdown(app, streams)


async def test_a_bad_settings_file_on_a_quiet_thread_reaches_the_owner_once(
    tmp_path: Path, sock_path: Path
) -> None:
    provider = FakeProvider([text_turn("one"), text_turn("two")])
    async with running(tmp_path, sock_path, provider) as (app, device, web):
        # After boot, whose sweep removes a folder with no session row, and after
        # the row: a chat being made starts with no settings file.
        await app.store.ensure_session(STRANGER, "imessage")
        folder = session_dir(STRANGER)
        folder.mkdir(parents=True)
        (folder / SETTINGS_FILE).write_text("model: [unclosed")
        ticks = app.hub.listen()
        for _ in range(2):
            await app.dispatcher.handle(wake(STRANGER))
            await next_frame(ticks, "tick", STRANGER)
        assert device.sent == []
        notices = [text for _thread, text in web.sent if SETTINGS_FILE in text]
        assert len(notices) == 1
        assert STRANGER in notices[0]
        assert {thread for thread, _text in web.sent} == {"web:main"}


async def test_owner_typing_into_a_stranger_thread_from_web_stays_quiet(
    tmp_path: Path, sock_path: Path
) -> None:
    provider = FakeProvider([text_turn("on my way")])
    async with running(tmp_path, sock_path, provider) as (app, device, _web):
        assert app.web_server is not None
        ticks = app.hub.listen()
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app.web_server.app),
            base_url="http://web",
        ) as client:
            resp = await client.post("/login", data={"password": "hunter2"})
            client.cookies.update(resp.cookies)
            resp = await client.post(
                "/send", json={"thread": STRANGER, "text": "you around?"}
            )
            assert resp.status_code == 202
            await next_frame(ticks, "tick", STRANGER)
        assert device.sent == []
        assert await assistant_texts(app, STRANGER) == ["on my way"]


async def test_a_stranger_chat_cannot_schedule_so_nothing_is_carded(
    tmp_path: Path, sock_path: Path
) -> None:
    create = {
        "action": "create",
        "description": "check in",
        "spec": "0 9 * * *",
        "prompt": "say hi",
    }
    provider = FakeProvider([tool_turn("schedule", create), text_turn("ok")])
    async with running(tmp_path, sock_path, provider) as (app, device, web):
        await app.dispatcher.handle(wake(STRANGER))
        assert await app.cron_service.list_enabled() == []
        assert device.sent == []
        assert web.sent == []
    results = [m for m in provider.calls[-1] if m["role"] == "tool"]
    assert results[-1]["content"] == "error: tool 'schedule' is not available here"


async def test_a_reply_card_from_a_stranger_chat_goes_to_the_cockpit_only(
    tmp_path: Path, sock_path: Path
) -> None:
    provider = FakeProvider(
        [tool_turn("reply", {"text": "hello"}), text_turn("sent"), text_turn("ok")]
    )
    async with running(tmp_path, sock_path, provider, gate_approved=("*",)) as (
        app,
        device,
        web,
    ):
        assert app.web_server is not None
        watcher = app.hub.listen(STRANGER)
        turn = asyncio.create_task(app.dispatcher.handle(wake(STRANGER)))
        card = await next_frame(watcher, "approval", STRANGER)
        assert f"reply({{'text': 'hello'}}) to {STRANGER}" in card["question"]
        assert (
            device.sent == []
        )  # nothing reaches the stranger before the owner says yes
        assert len(web.sent) == 1 and web.sent[0][0] == "web:main"
        assert STRANGER in web.sent[0][1]

        # The stranger's "yes" never answers the card.
        friend_yes = Message(
            channel="imessage", sender=STRANGER, thread_key=STRANGER, text="yes"
        )
        await app.dispatcher.handle(friend_yes)
        assert app.dispatcher.resolve_approval(friend_yes) is False
        assert all(
            "approve tool call" not in text for text in await _texts(app, STRANGER)
        )

        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app.web_server.app),
            base_url="http://web",
        ) as client:
            resp = await client.post("/login", data={"password": "hunter2"})
            client.cookies.update(resp.cookies)
            resp = await client.post("/approve", json={"id": 1, "answer": "yes"})
            assert resp.status_code == 200
        await turn
        assert device.sent == [(STRANGER, "hello")]


async def test_a_reply_on_the_owners_web_thread_is_sent(
    tmp_path: Path, sock_path: Path
) -> None:
    provider = FakeProvider([text_turn("morning")])
    async with running(tmp_path, sock_path, provider) as (app, _device, web):
        await app.dispatcher.handle(
            Message(channel="web", sender="system", thread_key="web:main", text="hi")
        )
        assert web.sent == [("web:main", "morning")]
        assert web.deltas


async def test_restart_notice_is_kept_in_the_web_thread(
    tmp_path: Path, sock_path: Path
) -> None:
    # Live only, the notice vanished on a page reload: it is recorded in the thread.
    async with running(tmp_path, sock_path, FakeProvider([])) as (app, _device, web):
        write_restart_notice(tmp_path, RestartNotice("web", "web:main"))
        await report_restart(app, tmp_path)
        rows = render_transcript(await app.store.load("web:main"))
        assert [row["text"] for row in rows if row["role"] == "chief"] == [
            "✅ restart success — back up"
        ]
        assert web.sent == [("web:main", "✅ restart success — back up")]


async def test_restart_notice_is_live_at_once_and_kept_after_the_resume(
    tmp_path: Path, sock_path: Path
) -> None:
    # A resumed turn can run for long, and chief can stop meanwhile: the owner is
    # told at once, and only the record waits for the reply it must follow.
    async with running(tmp_path, sock_path, FakeProvider([])) as (app, _device, web):
        ticks = app.hub.listen()
        app.dispatcher.hold(["web:main"])
        write_restart_notice(tmp_path, RestartNotice("web", "web:main"))
        reporting = asyncio.create_task(report_restart(app, tmp_path))

        async def told() -> bool:
            return bool(web.sent)

        await eventually(told)
        assert not reporting.done()
        assert await app.store.load("web:main") == []

        app.dispatcher.release("web:main")
        await reporting
        [recorded] = await app.store.load("web:main")
        assert recorded["content"] == "✅ restart success — back up"
        assert recorded[NOTICE_KEY] is True
        assert web.sent == [("web:main", "✅ restart success — back up")]
        # Open pages re-read the history on this.
        await next_frame(ticks, "tick", "web:main")


async def test_restart_notice_for_a_stranger_thread_goes_to_the_owner_instead(
    tmp_path: Path, sock_path: Path
) -> None:
    # A restart asked for from a turn in a stranger's thread must not text the
    # stranger "restart success (<model-authored rationale>)" after the reboot.
    async with running(tmp_path, sock_path, FakeProvider([])) as (app, device, web):
        write_restart_notice(tmp_path, RestartNotice("imessage", STRANGER, "fix x"))
        await report_restart(app, tmp_path)
        assert device.sent == []
        [(thread, text)] = web.sent
        assert thread == "web:main"
        assert text.startswith("✅ restart success — back up (fix x)")
        assert STRANGER in text
        write_restart_notice(tmp_path, RestartNotice("imessage", OWNER_HANDLE))
        await report_restart(app, tmp_path)
        assert device.sent == [(OWNER_HANDLE, "✅ restart success — back up")]


async def test_session_list_tags_owner_threads_and_the_primary_target(
    tmp_path: Path, sock_path: Path
) -> None:
    """Boot wires the owner handles and ``primary_target`` into ``session list``
    — the messaging skill's forward-to-owner rule sends to the row tagged
    primary, so that row must exist from boot (here iMessage is off, so it is
    ``web:main``, which otherwise gets a row only once someone chats there)."""
    provider = FakeProvider([tool_turn("session", {"action": "list"}), text_turn("ok")])
    async with running(tmp_path, sock_path, provider, gate_approved=("session",)) as (
        app,
        _device,
        _web,
    ):
        await app.store.ensure_session(OWNER_HANDLE, "imessage")
        await app.dispatcher.handle(wake(OWNER_HANDLE))
        listing = next(
            str(m["content"])
            for m in await app.store.load(OWNER_HANDLE)
            if m["role"] == "tool"
        )
    rows = {line.split()[1]: line for line in listing.splitlines()}
    assert "(owner, primary)" in rows["web:main"]
    assert "(owner)" in rows[OWNER_HANDLE]
    assert "primary" not in rows[OWNER_HANDLE]
