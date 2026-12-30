"""Browser e2e for the sidebar's rows (#494): which chats can be deleted, one line per
chat, the row buttons, folded squads and the touch menu, through Chromium against a real
daemon. Only the LLM is stubbed. Opt-in: marked ``browser`` like the cockpit tests.
"""

import asyncio
import re
import time

import pytest
from playwright.async_api import Browser, Locator, Page, expect

from chief.boot.app import App
from chief.web.live import mark_chat_read
from tests.boot.browser import login
from tests.boot.test_e2e_squads import (
    _crew,
    _open_menu,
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

pytestmark = [pytest.mark.browser, pytest.mark.timeout(120)]

PEER = "+15551234567"
CREW = {"squad": "crew"}
SHIELDED = re.compile(r"\bshielded\b")
UNREAD = re.compile(r"\bunread\b")
PINNED = re.compile(r"\bpinned\b")


async def _settled(page: Page) -> None:
    """Wait for the page's stream, and for the read of its chats that follows."""
    await expect(page.locator("#conn-label")).to_have_text("Connected")
    await page.evaluate("() => loadSessions()")


async def test_a_guarded_chat_has_no_delete_until_it_is_unguarded(
    live: tuple[App, str], browser: Browser
) -> None:
    app, base_url = live
    await _seed(app, "web:alpha")
    await app.store.set_shielded("web:alpha", True)
    page = await signed_in(browser, base_url)
    alpha = _row(page, "alpha")
    await expect(alpha).to_have_class(SHIELDED)
    await expect(alpha.locator(".kill")).to_be_hidden()

    menu = await _open_menu(page, "alpha")
    await menu.get_by_role("button", name="Unguard").click()
    await alpha.locator(".kill").click()
    await page.locator("#ask").get_by_role("button", name="Delete").click()
    await expect(alpha).to_have_count(0)
    assert await app.store.channel("web:alpha") is None


async def test_main_has_no_delete_even_unguarded(
    live: tuple[App, str], browser: Browser
) -> None:
    app, base_url = live
    await _seed(app, "web:main", "web:alpha")
    await app.store.set_verified("web:main", False)
    await app.store.set_shielded("web:main", False)
    page = await signed_in(browser, base_url)
    main = _row(page, "Main")
    await expect(main).not_to_have_class(SHIELDED)
    await expect(main.locator(".kill")).to_be_hidden()
    menu = await _open_menu(page, "Main")
    await expect(menu.get_by_role("button", name="Guard")).to_be_visible()
    await expect(menu.get_by_role("button", name="Delete chat")).to_have_count(0)


async def test_mains_menu_says_what_its_guard_stops(
    live: tuple[App, str], browser: Browser
) -> None:
    app, base_url = live
    await _seed(app, "web:main", "web:alpha")
    await app.store.set_verified("web:main", False)
    await app.store.set_shielded("web:main", False)
    page = await signed_in(browser, base_url)
    await _settled(page)
    menu = await _open_menu(page, "Main")
    await menu.get_by_role("button", name="Guard: only you can clear it").click()
    await expect(_row(page, "Main")).to_have_class(SHIELDED)

    menu = await _open_menu(page, "Main")
    unguard = "Unguard: agents can clear it too, with your OK"
    await expect(menu.get_by_role("button", name=unguard)).to_be_visible()
    await page.keyboard.press("Escape")
    menu = await _open_menu(page, "alpha")
    guard = "Guard: it can't be deleted, and only you can clear it"
    await expect(menu.get_by_role("button", name=guard)).to_be_visible()


async def test_a_stale_page_cannot_delete_a_guarded_chat(
    live: tuple[App, str], browser: Browser
) -> None:
    app, base_url = live
    await _seed(app, "web:alpha")
    # The page's read of the chat it opens would send a frame and refetch: keep it still
    await app.store.set_read_to("web:alpha", time.time() + 3600)
    page = await signed_in(browser, base_url)
    await _settled(page)
    await app.store.set_shielded("web:alpha", True)  # below the manager: no frame

    alpha = _row(page, "alpha")
    await alpha.locator(".kill").click()
    await page.locator("#ask").get_by_role("button", name="Delete").click()
    await expect(page.locator("#toast")).to_contain_text("unguard it first")
    await expect(alpha.locator(".kill")).to_be_hidden()  # the page caught up
    await expect(alpha).to_have_class(SHIELDED)
    assert await app.store.channel("web:alpha") == "web"


async def test_deleting_an_imessage_chat_warns_that_it_can_come_back(
    live: tuple[App, str], browser: Browser
) -> None:
    app, base_url = live
    await app.store.ensure_session(PEER, "imessage")
    page = await signed_in(browser, base_url)
    row = page.locator(f'#buflist li[data-thread="{PEER}"]')
    await row.locator(".kill").click()
    ask = page.locator("#ask")
    await expect(ask).to_contain_text("comes back empty")
    await expect(ask).to_contain_text("has a schedule for it")
    await ask.get_by_role("button", name="Cancel").click()
    await expect(ask).to_be_hidden()
    assert await app.store.channel(PEER) == "imessage"

    await row.locator(".kill").click()
    await ask.get_by_role("button", name="Delete").click()
    await expect(row).to_have_count(0)
    assert await app.store.channel(PEER) is None


async def test_a_terminal_chat_is_deleted_with_its_x(
    live: tuple[App, str], browser: Browser
) -> None:
    app, base_url = live
    await app.store.ensure_session("cli:home", "cli")
    page = await signed_in(browser, base_url)
    row = page.locator('#buflist li[data-thread="cli:home"]')
    await row.locator(".kill").click()
    ask = page.locator("#ask")
    await expect(ask).to_be_visible()
    await expect(ask).not_to_contain_text("comes back empty")
    await ask.get_by_role("button", name="Delete").click()
    await expect(row).to_have_count(0)
    assert await app.store.channel("cli:home") is None


async def _reply_in(page: Page, base_url: str, thread: str, text: str) -> None:
    """Send the owner's text to a chat that is not on screen, for its routed reply."""
    sent = await page.request.post(
        f"{base_url}/send", data={"thread": thread, "text": text}
    )
    assert sent.ok


async def test_a_chat_is_one_line_with_an_icon_for_its_channel(
    live: tuple[App, str], browser: Browser, provider: FakeProvider
) -> None:
    app, base_url = live
    await _seed(app, "web:alpha", "web:kept")
    await app.store.set_shielded("web:kept", True)
    await app.store.ensure_session(PEER, "imessage")
    await app.store.ensure_session("cli:home", "cli")
    provider.route("PING", [text_turn("the answer")])
    page = await signed_in(browser, base_url)
    await _settled(page)

    for title, channel in ((PEER, "iMessage"), ("cli:home", "Terminal")):
        row = _row(page, title)
        await expect(row.locator(".face svg")).to_be_visible()
        await expect(row.locator(".open > .sr")).to_contain_text(channel)
    alpha = _row(page, "alpha")
    await expect(alpha.locator(".face")).to_have_text("a")

    await _reply_in(page, base_url, "web:alpha", "PING")
    await expect(alpha).to_have_class(UNREAD)
    await expect(alpha).not_to_contain_text("the answer")
    await expect(_row(page, "kept")).to_have_class(SHIELDED)
    # It shows on a filled row too, so it inverts what it covers as the fill does.
    assert (
        await _row(page, "kept").evaluate(
            "(row) => getComputedStyle("
            "row.querySelector('.name'), '::before').mixBlendMode"
        )
        == "difference"
    )
    heights = await page.locator("#buflist .open").evaluate_all(
        "(rows) => rows.map((row) => row.getBoundingClientRect().height)"
    )
    assert len(heights) == 5 and max(heights) - min(heights) < 0.5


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


async def test_a_squads_buttons_show_on_hover_or_focus_and_lean_to_the_cursor(
    live: tuple[App, str], browser: Browser
) -> None:
    app, base_url = live
    await _seed(app, "web:alpha", "web:beta")
    await _crew(app)
    page = await signed_in(browser, base_url)
    header = _squad(page, "crew")
    add, kill = header.locator(".add"), header.locator(".kill")
    await expect(add).to_have_css("opacity", "0")
    await expect(kill).to_have_css("opacity", "0")

    await header.locator(".squad-name").hover()
    await expect(add).to_have_css("opacity", "0.75")
    await expect(kill).to_have_css("opacity", "0.75")
    await add.hover(position={"x": 3, "y": 12})
    assert await add.evaluate("(b) => parseFloat(b.style.getPropertyValue('--x'))") < 0

    await page.mouse.move(700, 300)
    await expect(add).to_have_css("opacity", "0")
    await page.keyboard.press("Tab")  # so focus counts as the keyboard's
    await header.locator(".squad-name").focus()
    await expect(add).to_have_css("opacity", "0.75")

    buttons = page.locator("#buflist .rowbtn")
    assert await buttons.count() > 0
    assert await buttons.evaluate_all(
        "(all) => all.every((b) => b.classList.contains('magnet'))"
    )


async def _fold(page: Page) -> Locator:
    """Fold the squad crew; its header."""
    header = _squad(page, "crew")
    await header.locator(".fold").click()
    await expect(header.locator(".fold")).to_have_attribute("aria-expanded", "false")
    await expect(page.locator("#buflist li[data-thread]")).to_have_count(1)
    return header


async def test_a_folded_squad_stays_folded_after_a_reload(
    live: tuple[App, str], browser: Browser
) -> None:
    app, base_url = live
    await _seed(app, "web:main", "web:alpha", "web:beta")
    await _crew(app)
    page = await signed_in(browser, base_url)
    fold = _squad(page, "crew").get_by_role("button", name="Chats in crew")
    rows = page.locator("#buflist li[data-thread]")
    await expect(rows).to_have_count(3)
    await expect(fold).to_have_attribute("aria-expanded", "true")
    await _fold(page)

    await page.reload()
    await expect(fold).to_have_attribute("aria-expanded", "false")
    await expect(rows).to_have_count(1)
    await fold.click()
    await expect(rows).to_have_count(3)
    await page.reload()
    await expect(fold).to_have_attribute("aria-expanded", "true")
    await expect(rows).to_have_count(3)


async def test_a_folded_squad_shows_news_and_that_it_is_stopped(
    live: tuple[App, str], browser: Browser, provider: FakeProvider
) -> None:
    app, base_url = live
    await _seed(app, "web:alpha", "web:beta", "web:main")
    await _crew(app)
    provider.route("PING", [text_turn("ok")])
    page = await signed_in(browser, base_url)
    await _row(page, "Main").locator(".open").click()
    await _settled(page)
    header = await _fold(page)
    dot, stopped = header.locator(".dot"), header.locator(".squad-stopped")
    await expect(dot).to_be_hidden()

    await _reply_in(page, base_url, "web:beta", "PING")
    await expect(dot).to_be_visible()
    await expect(header.locator("> .sr")).to_contain_text("New messages")
    assert (await page.request.post(f"{base_url}/squads/stop", data=CREW)).ok
    await expect(stopped).to_be_visible()

    await header.locator(".fold").click()
    await expect(dot).to_be_hidden()  # its row shows it now
    await expect(_row(page, "beta")).to_have_class(UNREAD)


async def test_a_folded_squad_shows_who_waits_on_the_owner(
    live: tuple[App, str], browser: Browser, provider: FakeProvider
) -> None:
    app, base_url = live
    await _seed(app, "web:main", "web:alpha", "web:beta")
    await _crew(app)
    write = tool_turn("write_file", {"path": "probe.txt", "content": "hi"})
    provider.route("LEAD-WRITE", [write, text_turn("wrote")])
    page = await signed_in(browser, base_url)
    header = await _fold(page)
    icons = header.locator(".icons .icon")
    await expect(icons).to_have_count(0)
    await _reply_in(page, base_url, "web:beta", "LEAD-WRITE")
    await expect(icons).to_have_count(1)
    await expect(icons).to_have_attribute("data-status", "needs_you")
    await expect(icons.locator(".face")).to_have_text("b")

    await header.locator(".fold").click()
    await _row(page, "beta").locator(".open").click()
    await page.get_by_role("button", name="Don\u2019t allow").click()
    await expect(_row(page, "beta").locator(".icon")).to_have_attribute(
        "data-status", "idle"
    )


async def test_folding_the_open_chat_marks_its_squad(
    live: tuple[App, str], browser: Browser
) -> None:
    app, base_url = live
    await _seed(app, "web:main", "web:alpha", "web:beta")
    await _crew(app)
    page = await signed_in(browser, base_url)
    await _row(page, "alpha").locator(".open").click()
    header = _squad(page, "crew")
    here = re.compile(r"\bhere\b")
    await expect(header).not_to_have_class(here)  # its own row is marked
    await _fold(page)
    await expect(header).to_have_class(here)
    await expect(header.locator("> .sr")).to_contain_text("Has the open chat")

    # Alt+digit counts the rows on screen, so it never opens a hidden one.
    await page.keyboard.press("Alt+1")
    await expect(page.locator("#title")).to_have_text("Main")
    await expect(header).not_to_have_class(here)


async def test_on_a_touch_screen_a_squads_buttons_are_in_its_menu(
    live: tuple[App, str], browser: Browser
) -> None:
    app, base_url = live
    await _seed(app, "web:alpha", "web:beta")
    await _crew(app)
    page = await browser.new_page(
        viewport={"width": 390, "height": 700}, has_touch=True, is_mobile=True
    )
    await login(page, base_url)
    assert await page.evaluate("matchMedia('(hover: none)').matches")
    await page.locator("#menu").tap()
    header = _squad(page, "crew")
    await expect(header.locator(".more")).to_be_visible()
    await expect(header.locator(".add")).to_be_hidden()
    await expect(header.locator(".kill")).to_be_hidden()

    menu, dialog = page.locator("#rowmenu"), page.locator("#squad-ask")
    for label, title in (
        ("New session in crew", "New session in crew"),
        ("Delete squad crew", "Delete squad crew?"),
    ):
        await header.get_by_role("button", name="Squad actions for crew").tap()
        await menu.get_by_role("button", name=label).tap()
        await expect(dialog.locator("#sq-title")).to_have_text(title)
        await dialog.locator("#sq-cancel").tap()
        await expect(dialog).to_be_hidden()


async def _phone(browser: Browser, base_url: str) -> Page:
    """A touch phone with its sidebar open."""
    page = await browser.new_page(
        viewport={"width": 390, "height": 700}, has_touch=True, is_mobile=True
    )
    await login(page, base_url)
    assert await page.evaluate("matchMedia('(hover: none)').matches")
    await page.locator("#menu").tap()
    return page


async def _clipped(label: Locator) -> bool:
    """Whether a label is only there for a reader: its box is a pixel or less wide."""
    box = await label.bounding_box()
    return box is not None and box["width"] <= 1


async def test_on_a_touch_screen_a_chat_has_only_its_menu_and_keeps_its_name(
    live: tuple[App, str], browser: Browser
) -> None:
    app, base_url = live
    await _seed(app, "web:Lisbon trip")
    page = await _phone(browser, base_url)
    row = _row(page, "Lisbon trip")
    await expect(row.locator(".more")).to_be_visible()
    await expect(row.locator(".kill")).to_be_hidden()
    await expect(row.locator(".pin")).to_be_hidden()
    assert await row.locator(".name").evaluate(
        "(n) => n.scrollWidth <= n.clientWidth + 1"
    )  # the whole name fits

    menu = await _open_menu(page, "Lisbon trip")
    await menu.get_by_role("button", name="Delete chat", exact=True).click()
    await page.locator("#ask").get_by_role("button", name="Delete").click()
    await expect(row).to_have_count(0)
    assert await app.store.channel("web:Lisbon trip") is None


async def test_a_chats_menu_has_its_own_actions_before_the_squad_moves(
    live: tuple[App, str], browser: Browser
) -> None:
    app, base_url = live
    await _seed(app, "web:main", "web:alpha", "web:beta", "web:gamma")
    await _squads(app).insert("crew", "web:beta", made=False)
    page = await signed_in(browser, base_url)
    await _settled(page)
    items = (await _open_menu(page, "gamma")).locator("button")
    guard = "Guard: it can't be deleted, and only you can clear it"
    verify = "Verify: its messages to others count as yours"
    moves = [
        "Add to crew",
        "Join a new squad led by alpha",
        "Join a new squad led by Main",
    ]
    order = await items.all_text_contents()
    assert order[:5] == ["Pin", guard, verify, "Delete chat", moves[0]]
    assert sorted(order[4:]) == sorted(moves)
    await expect(items.first).to_be_focused()

    # With neither a pin nor a guard to offer, Delete still does not take the focus.
    await page.keyboard.press("Escape")
    await page.evaluate("sessionOf('web:gamma').last = null")
    await _open_menu(page, "gamma")
    order = await items.all_text_contents()
    assert (order[0], order[-1]) == (moves[0], "Delete chat")
    await expect(items.first).to_be_focused()


async def test_on_a_phone_guard_and_delete_show_without_scrolling_the_menu(
    live: tuple[App, str], browser: Browser
) -> None:
    app, base_url = live
    await _seed(app, *(f"web:chat {n}" for n in range(12)))
    page = await _phone(browser, base_url)
    menu = await _open_menu(page, "chat 5")
    assert await menu.evaluate("(m) => m.scrollHeight > m.clientHeight")
    for name in ("Guard", "Delete chat"):
        item = menu.get_by_role("button", name=name)
        await expect(item).to_be_in_viewport(ratio=1)


async def test_on_a_touch_screen_the_open_chat_keeps_its_marks_in_its_row(
    live: tuple[App, str], browser: Browser
) -> None:
    # The row's own fill circle is a pseudo-element and is clipped, so scrollWidth
    # overstates the row; only real child boxes are checked against its edge.
    _, base_url = live
    page = await _phone(browser, base_url)
    await page.locator('#buflist li[data-thread="web:main"] .open').tap()
    await page.locator("#menu").tap()
    await _settled(page)
    row = page.locator('#buflist li[data-thread="web:main"] .open')
    spilled = await row.evaluate(
        """(row) => { const edge = row.getBoundingClientRect().right;
        return [...row.children].filter((n) => {
          const b = n.getBoundingClientRect();
          return b.width > 1 && b.right > edge + 1; }).map((n) => n.className); }"""
    )
    assert spilled == []


async def test_a_verified_chat_shows_a_check_mark_that_says_so(
    live: tuple[App, str], browser: Browser
) -> None:
    app, base_url = live
    await _seed(app, "web:alpha", "web:beta")
    await app.store.set_shielded("web:beta", True)  # guarded, not verified
    page = await signed_in(browser, base_url)
    await _settled(page)
    alpha, beta, tip = _row(page, "alpha"), _row(page, "beta"), page.locator("#tip")
    words = alpha.locator(".open > .sr")
    await expect(beta).to_have_class(SHIELDED)
    for row in (alpha, beta):
        await expect(row.locator(".check")).to_be_hidden()
        await expect(row.locator(".open > .sr")).not_to_contain_text("Verified")

    menu = await _open_menu(page, "alpha")
    await menu.get_by_role("button", name="Verify").click()
    check = alpha.locator(".check")
    await expect(check).to_be_visible()
    await expect(words).to_contain_text("Guarded. Verified")
    await expect(beta.locator(".check")).to_be_hidden()
    await check.hover()
    await expect(tip).to_have_text("Verified")
    await alpha.locator(".name").hover()
    await expect(tip).to_be_hidden()

    menu = await _open_menu(page, "alpha")
    await menu.get_by_role("button", name="Unverify").click()
    await expect(check).to_be_hidden()
    await expect(words).not_to_contain_text("Verified")


@pytest.mark.parametrize("width", [1280, 390])
async def test_the_check_mark_and_the_shield_have_room_side_by_side(
    live: tuple[App, str], browser: Browser, width: int
) -> None:
    app, base_url = live
    long = "a chat whose name is far too long for its row"
    await _seed(app, f"web:{long}")
    await app.store.set_verified(f"web:{long}", True)
    await app.store.set_shielded(f"web:{long}", True)
    if width == 390:
        page = await _phone(browser, base_url)
    else:
        page = await signed_in(browser, base_url, width)
    row = _row(page, long)
    await expect(row.locator(".check")).to_be_visible()
    await expect(row).to_have_class(SHIELDED)
    # The shield is drawn at the start of the name's own box.
    edges = await row.evaluate(
        """(row) => ["icon", "check", "name", "when"].flatMap((cls) => {
          const b = row.querySelector("." + cls).getBoundingClientRect();
          return [b.left, b.right]; })"""
    )
    assert edges == sorted(edges)
    assert await row.locator(".name").evaluate(
        "(n) => n.clientWidth > 4 * parseFloat(getComputedStyle(n).fontSize)"
    )  # and the name keeps some room of its own


async def test_on_a_touch_screen_a_pinned_chat_shows_a_pin_mark(
    live: tuple[App, str], browser: Browser
) -> None:
    app, base_url = live
    await _seed(app, "web:alpha")
    page = await _phone(browser, base_url)
    row = _row(page, "alpha")
    menu = await _open_menu(page, "alpha")
    await menu.get_by_role("button", name="Pin", exact=True).click()
    await expect(row).to_have_class(PINNED)
    await expect(row.locator(".pinmark")).to_be_visible()
    await expect(row.locator(".pin")).to_be_hidden()

    menu = await _open_menu(page, "alpha")
    await expect(menu.get_by_role("button", name="Unpin", exact=True)).to_be_visible()


async def test_on_a_touch_screen_a_folded_header_keeps_its_name_and_lines_up_its_dot(
    live: tuple[App, str], browser: Browser, provider: FakeProvider
) -> None:
    app, base_url = live
    await _seed(app, "web:main", "web:alpha", "web:beta")
    await _crew(app)
    write = tool_turn("write_file", {"path": "probe.txt", "content": "hi"})
    provider.route("LEAD-WRITE", [write, text_turn("wrote")])
    page = await _phone(browser, base_url)
    header = await _fold(page)
    await page.locator("#buflist li[data-thread] .open").click()  # Main on screen
    await _reply_in(page, base_url, "web:beta", "LEAD-WRITE")
    await page.locator("#menu").tap()  # opening a chat closed the sidebar
    await expect(page.locator("#buffers")).to_be_visible()
    await expect(header.locator(".icons .icon")).to_be_visible()

    assert (await page.request.post(f"{base_url}/squads/stop", data=CREW)).ok
    stopped = header.locator(".squad-stopped")
    await expect(stopped.locator("svg")).to_be_visible()
    assert await _clipped(stopped.locator(".label"))  # the pause mark alone shows
    assert await header.locator(".squad-name").evaluate(
        "(n) => n.scrollWidth <= n.clientWidth + 1"
    )  # the name keeps its room

    # the drawer slides in: measure once its animation has finished
    await page.wait_for_function("() => document.getAnimations().length === 0")
    dot = header.locator(".dot")
    await expect(dot).to_be_visible()
    dot_right = await dot.evaluate("(d) => d.getBoundingClientRect().right")
    when_right = await page.locator("#buflist li[data-thread] .when").first.evaluate(
        "(w) => w.getBoundingClientRect().right"
    )
    assert abs(dot_right - when_right) <= 1  # the rows' dots line up with it
