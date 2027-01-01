"""Browser e2e for the unread dots (#521): a reply, a read in another tab or on the
phone, and a turn that leaves nothing new to read, through Chromium against a real
daemon. Only the LLM is stubbed. Opt-in: marked ``browser`` like the sidebar tests.
"""

import asyncio
import time

import pytest
from playwright.async_api import Browser, Page, Route, expect

from chief.boot.app import App
from chief.web.live import mark_chat_read
from tests.boot.test_e2e_sidebar import UNREAD, _reply_in, _settled
from tests.boot.test_e2e_squads import (
    _crew,
    _posts,
    _row,
    _seed,
    _squad,
    _squads,
    browser,
    live,
    provider,
    signed_in,
)
from tests.fakes import FakeProvider, text_turn, tool_turn

__all__ = ["browser", "live", "provider"]  # fixtures

pytestmark = [
    pytest.mark.browser,
    pytest.mark.timeout(120),
    pytest.mark.asyncio(loop_scope="module"),  # the loop its Chromium runs on
]


async def _reply_ticked(
    app: App, base_url: str, page: Page, thread: str, text: str
) -> None:
    """Send the owner's text to a chat and return once its turn has ended on the hub."""
    ticks = app.hub.listen()
    try:
        await _reply_in(page, base_url, thread, text)
        while True:
            frame = await asyncio.wait_for(ticks.get(), timeout=10)
            if frame["type"] == "tick" and frame["thread"] == thread:
                return
    finally:
        app.hub.drop(ticks)


async def test_a_reply_stays_unread_through_a_reload(
    live: tuple[App, str], browser: Browser, provider: FakeProvider
) -> None:
    app, base_url = live
    await _seed(app, "web:alpha", "web:main")
    provider.route("PING", [text_turn("the answer")])
    provider.route("PONG", [text_turn("main answer")])
    page = await signed_in(browser, base_url)
    await _row(page, "Main").locator(".open").click()
    await _settled(page)
    await _reply_ticked(app, base_url, page, "web:alpha", "PING")
    await expect(_row(page, "alpha")).to_have_class(UNREAD)
    # Main takes the newest message, so the reload opens it and leaves alpha shut
    await _reply_ticked(app, base_url, page, "web:main", "PONG")
    await page.reload()
    await _settled(page)
    await expect(_row(page, "alpha")).to_have_class(UNREAD)


async def test_a_read_elsewhere_keeps_a_dot_that_newer_news_earned(
    live: tuple[App, str], browser: Browser, provider: FakeProvider
) -> None:
    app, base_url = live
    await _seed(app, "web:alpha", "web:main")
    provider.route("PING", [text_turn("the answer")])
    page = await signed_in(browser, base_url)
    await _row(page, "Main").locator(".open").click()
    await _settled(page)
    before = time.time()
    await _reply_ticked(app, base_url, page, "web:alpha", "PING")
    await expect(_row(page, "alpha")).to_have_class(UNREAD)
    # The owner read up to before the reply, so the reply is still news
    async with page.expect_response(
        lambda r: r.url.endswith("/sessions"), timeout=10_000
    ):
        await mark_chat_read(app.store, app.hub, "web:alpha", before)
    await _settled(page)
    await expect(_row(page, "alpha")).to_have_class(UNREAD)


async def test_reading_a_chat_in_another_tab_clears_its_dot(
    live: tuple[App, str], browser: Browser, provider: FakeProvider
) -> None:
    app, base_url = live
    await _seed(app, "web:alpha", "web:main")
    provider.route("PING", [text_turn("the answer")])
    watcher = await signed_in(browser, base_url)
    await _row(watcher, "Main").locator(".open").click()
    await _settled(watcher)
    await _reply_ticked(app, base_url, watcher, "web:alpha", "PING")
    await expect(_row(watcher, "alpha")).to_have_class(UNREAD)

    reader = await signed_in(browser, base_url)
    await _row(reader, "Main").locator(".open").click()
    await _row(reader, "alpha").locator(".open").click()
    await expect(_row(watcher, "alpha")).not_to_have_class(UNREAD)


async def test_a_reply_that_lands_in_the_open_chat_is_read(
    live: tuple[App, str], browser: Browser, provider: FakeProvider
) -> None:
    app, base_url = live
    await _seed(app, "web:alpha", "web:main")
    provider.route("PING", [text_turn("the answer")])
    provider.route("PONG", [text_turn("main answer")])
    page = await signed_in(browser, base_url)
    await _row(page, "alpha").locator(".open").click()
    await _settled(page)
    async with page.expect_response(lambda r: r.url.endswith("/read"), timeout=10_000):
        await _reply_ticked(app, base_url, page, "web:alpha", "PING")
    await expect(page.locator("#log")).to_contain_text("the answer")
    await _reply_ticked(app, base_url, page, "web:main", "PONG")
    await page.reload()
    await _settled(page)
    await expect(_row(page, "alpha")).not_to_have_class(UNREAD)


async def test_a_turn_with_only_a_tool_call_leaves_no_dot(
    live: tuple[App, str], browser: Browser, provider: FakeProvider
) -> None:
    app, base_url = live
    await _seed(app, "web:alpha", "web:beta", "web:main")
    # the tool's result goes back to the model, which answers with no text
    provider.route(
        "WAIT", [tool_turn("read_file", {"path": "nope.txt"}), text_turn("")]
    )
    provider.route("PING", [text_turn("the answer")])
    page = await signed_in(browser, base_url)
    await _row(page, "Main").locator(".open").click()
    await _settled(page)
    await _reply_ticked(app, base_url, page, "web:alpha", "WAIT")
    # beta's tick follows alpha's on this stream, so its dot means alpha's was read
    await _reply_ticked(app, base_url, page, "web:beta", "PING")
    await expect(_row(page, "beta")).to_have_class(UNREAD)
    await expect(_row(page, "alpha")).not_to_have_class(UNREAD)


async def test_a_text_seen_mid_turn_is_read_when_the_owner_switches_chats(
    live: tuple[App, str], browser: Browser
) -> None:
    app, base_url = live
    await _seed(app, "web:alpha", "web:main")
    page = await signed_in(browser, base_url)
    await page.evaluate(
        """() => { const post = postJSON; window.posts = [];
          postJSON = (...args) => { const sent = post(...args);
            posts.push(sent); return sent; }; }"""
    )
    await _row(page, "alpha").locator(".open").click()
    # Let opening it finish: a list or a read still on its way would clear the dot too
    await page.wait_for_function("held === null")
    await page.route("**/sessions", lambda route: route.fulfill(status=500))
    await page.evaluate("Promise.all([sessionsLoad, ...posts])")
    # What a turn stores and shows before it ends: no tick follows it yet
    said = {"role": "assistant", "content": "on it"}
    await app.store.append("web:alpha", [said])
    app.hub.broadcast(
        {"type": "text", "thread": "web:alpha", "call_id": "t1", "text": "on it"}
    )
    await expect(page.locator("#log")).to_contain_text("on it")
    await _row(page, "Main").locator(".open").click()
    await page.unroute("**/sessions")
    await _settled(page)
    await expect(_row(page, "alpha")).not_to_have_class(UNREAD)


async def _alpha_open(app: App, browser: Browser, base_url: str) -> Page:
    """A page with alpha open and Main to switch to, its stream live and history in."""
    await _seed(app, "web:alpha", "web:main")
    page = await signed_in(browser, base_url)
    await _row(page, "alpha").locator(".open").click()
    await expect(page.locator("#title")).to_have_text("alpha")
    await expect(page.locator("#conn")).to_have_class("live")
    await page.wait_for_function("held === null")
    return page


async def _stream_down(app: App, page: Page) -> None:
    """Cut the page's stream and refuse its reconnects; other requests still work."""
    await page.route("**/events*", lambda route: route.abort())
    app.hub.close()
    await expect(page.locator("#conn")).to_have_class("down")


async def _read_by_opening(
    page: Page, title: str = "Main", silent_ms: int = 0
) -> list[str]:
    """Click a chat, ``silent_ms`` after the last frame; the chats that marks read."""
    read: list[str] = (
        await _row(page, title)
        .locator(".open")
        .evaluate(
            """(open, silentMs) => { const post = postJSON, read = [];
          postJSON = (url, body, ...rest) => {
            if (url === "/read") read.push(body.thread);
            return post(url, body, ...rest); };
          lastFrame -= silentMs; open.click(); postJSON = post; return read; }""",
            silent_ms,
        )
    )
    return read


async def test_leaving_a_chat_while_the_stream_is_down_does_not_mark_it_read(
    live: tuple[App, str], browser: Browser
) -> None:
    app, base_url = live
    page = await _alpha_open(app, browser, base_url)
    await _stream_down(app, page)
    assert await _read_by_opening(page) == []


async def test_leaving_a_chat_while_its_history_loads_does_not_mark_it_read(
    live: tuple[App, str], browser: Browser
) -> None:
    app, base_url = live
    page = await _alpha_open(app, browser, base_url)
    await page.route("**/history?*", lambda route: None)  # never answered
    await page.evaluate("() => { resync('web:alpha'); }")
    assert await _read_by_opening(page) == []


async def test_leaving_a_chat_after_a_silent_stream_does_not_mark_it_read(
    live: tuple[App, str], browser: Browser
) -> None:
    app, base_url = live
    page = await _alpha_open(app, browser, base_url)
    assert await _read_by_opening(page, silent_ms=60_000) == []


async def test_leaving_a_chat_while_the_page_is_current_marks_it_read(
    live: tuple[App, str], browser: Browser
) -> None:
    app, base_url = live
    page = await _alpha_open(app, browser, base_url)
    assert await _read_by_opening(page) == ["web:alpha"]


async def test_opening_a_chat_marks_it_read_only_once_its_history_shows(
    live: tuple[App, str], browser: Browser, provider: FakeProvider
) -> None:
    app, base_url = live
    await _seed(app, "web:alpha", "web:main")
    provider.route("PING", [text_turn("the answer")])
    page = await signed_in(browser, base_url)
    await _row(page, "Main").locator(".open").click()
    await _settled(page)
    await _reply_ticked(app, base_url, page, "web:alpha", "PING")
    await expect(_row(page, "alpha")).to_have_class(UNREAD)
    answer = asyncio.Event()

    async def held_back(route: Route) -> None:
        await answer.wait()
        await route.continue_()

    await page.route("**/history?*", held_back)
    reads: list[str] = []
    page.on(
        "request",
        lambda r: reads.append(r.post_data or "") if r.url.endswith("/read") else None,
    )
    async with page.expect_request("**/history?thread=web%3Aalpha"):
        await _row(page, "alpha").locator(".open").click()
    await _settled(page)  # the chat list, which calls alpha unread, is in
    assert not [read for read in reads if "web:alpha" in read]
    await expect(_row(page, "alpha")).to_have_class(UNREAD)

    async with page.expect_request("**/read"):
        answer.set()
    await expect(page.locator("#log")).to_contain_text("the answer")
    await expect(_row(page, "alpha")).not_to_have_class(UNREAD)


async def test_a_chat_whose_history_failed_is_read_only_after_a_later_load(
    live: tuple[App, str], browser: Browser
) -> None:
    app, base_url = live
    page = await _alpha_open(app, browser, base_url)
    await page.route("**/history?*", lambda route: route.fulfill(status=500))
    await page.evaluate("connect('web:alpha')")
    await expect(page.locator("#toast")).to_contain_text("load this chat")
    assert await _read_by_opening(page) == []

    await page.unroute("**/history?*")
    await _row(page, "alpha").locator(".open").click()
    await page.wait_for_function("held === null")
    assert await _read_by_opening(page) == ["web:alpha"]


async def test_clicking_the_open_chat_while_the_stream_is_down_does_not_read_it(
    live: tuple[App, str], browser: Browser
) -> None:
    app, base_url = live
    page = await _alpha_open(app, browser, base_url)
    assert await _read_by_opening(page, "alpha") == ["web:alpha"]
    await _stream_down(app, page)
    assert await _read_by_opening(page, "alpha") == []


async def test_a_squad_deleted_while_the_stream_is_down_does_not_read_the_chat_behind(
    live: tuple[App, str], browser: Browser
) -> None:
    app, base_url = live
    await _seed(app, "web:beta")
    page = await _alpha_open(app, browser, base_url)
    await _crew(app)
    await page.evaluate("loadSessions()")
    await _squad(page, "crew").locator(".squad-name").click()
    await expect(page.locator("#sp-members li")).to_have_count(2)
    await _stream_down(app, page)
    news = {"role": "assistant", "content": "the news"}
    await app.store.append("web:alpha", [news])
    [crew] = await _squads(app).all()
    await _squads(app).delete(crew.id)
    reads: list[str] = []
    page.on("request", lambda r: reads.append(r.url) if "/read" in r.url else None)
    await page.evaluate("loadSessions()")
    await expect(page.locator("#toast")).to_have_text("crew was deleted.")
    assert await page.evaluate("onScreen('web:alpha')")
    assert reads == []


async def test_a_group_chat_post_marks_its_squad_until_it_is_seen_in_any_tab(
    live: tuple[App, str], browser: Browser
) -> None:
    app, base_url = live
    await _seed(app, "web:alpha", "web:beta")
    await _crew(app)
    await _posts(app, (None, "from the owner"))
    watcher = await signed_in(browser, base_url)
    mark = _squad(watcher, "crew")
    await expect(mark).to_be_visible()
    await expect(mark).not_to_have_class(UNREAD)  # the owner's own is no news

    await _posts(app, ("web:alpha", "news"))
    await watcher.evaluate("loadSessions()")
    await expect(mark).to_have_class(UNREAD)
    await expect(mark).to_contain_text("New messages")

    # Settings covers the page: nothing is seen there.
    reader = await signed_in(browser, base_url)
    await reader.locator("#settings-open").click()
    await expect(mark).to_have_class(UNREAD)
    await _squad(reader, "crew").locator(".squad-name").click()

    await expect(reader.locator("#sp-posts")).to_contain_text("news")
    await expect(_squad(reader, "crew")).not_to_have_class(UNREAD)
    await expect(mark).not_to_have_class(UNREAD)


async def test_a_squad_opens_from_settings_before_any_chat_has(
    live: tuple[App, str], browser: Browser
) -> None:
    app, base_url = live
    await _seed(app, "web:alpha", "web:beta")
    await _crew(app)
    await _posts(app, ("web:alpha", "news"))
    page = await signed_in(browser, base_url)
    errors: list[str] = []
    page.on("pageerror", lambda error: errors.append(str(error)))
    asked = asyncio.Event()

    async def late(route: Route) -> None:
        await asked.wait()
        await route.continue_()

    await page.route("**/sessions", late)
    await page.reload()
    await page.locator("#settings-open").click()
    asked.set()
    await _squad(page, "crew").locator(".squad-name").click()

    await expect(page.locator("#sp-posts")).to_contain_text("news")
    assert errors == []
