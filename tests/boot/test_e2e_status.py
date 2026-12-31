"""Browser e2e for the sidebar's status ring (#495): what each chat's round icon shows,
and the words that say it. Through Chromium against a real daemon. Opt-in: marked
``browser`` like the other e2e tests.
"""

import asyncio
from datetime import datetime, timedelta

import pytest
from playwright.async_api import APIResponse, Browser, Locator, Page, Route, expect

from chief.boot.app import App
from tests.boot.browser import login
from tests.boot.test_e2e_sidebar import _fold, _phone, _settled
from tests.boot.test_e2e_squads import (
    _open_menu,
    _row,
    _seed,
    _squads,
    browser,
    live,
    provider,
    signed_in,
)

__all__ = ["browser", "live", "provider"]  # fixtures

pytestmark = [
    pytest.mark.browser,
    pytest.mark.timeout(120),
    pytest.mark.asyncio(loop_scope="module"),  # the loop its Chromium runs on
]

STATUSES = {
    "needs_you": "Needs you",
    "error": "Error",
    "working": "Working",
    "stopped": "Stopped",
    "waiting": "Waiting",
    "idle": "Idle",
}


_FAKE_NOW = datetime(2030, 1, 1, 9, 0)


def _icon(page: Page, title: str) -> Locator:
    return _row(page, title).locator(".icon")


async def _scripted(page: Page) -> None:
    """Leave the page's statuses to ``_say``: no later list says the real ones."""
    await _settled(page)
    await page.route("**/sessions", lambda route: route.fulfill(status=500))


async def _frozen_clock(page: Page) -> None:
    """Fake timers that move only with ``run_for``: real time must not count too."""
    await page.clock.install(time=_FAKE_NOW)
    await page.clock.pause_at(_FAKE_NOW + timedelta(seconds=1))


async def _say(page: Page, thread: str, status: str, reason: str = "") -> None:
    """Give the page a status as a frame would; Working shows a second later."""
    await page.evaluate(
        "([thread, st]) => setStatus(thread, st)",
        [thread, {"status": status, "reason": reason}],
    )


async def test_each_status_has_its_own_ring_and_words(
    live: tuple[App, str], browser: Browser
) -> None:
    app, base_url = live
    await _seed(app, *(f"web:chat {status}" for status in STATUSES))
    page = await signed_in(browser, base_url)
    await _scripted(page)
    drawn = set()
    for status, words in STATUSES.items():
        await _say(page, f"web:chat {status}", status, "why")
        icon = _icon(page, f"chat {status}")
        await expect(icon).to_have_attribute("data-status", status)
        await expect(icon.locator(".sr")).to_have_text(f"{words}: why")
        await expect(icon.locator(".face")).to_have_text("c")
        drawn.add(
            await icon.evaluate(
                """(icon) => { const style = (cls) =>
                  getComputedStyle(icon.querySelector(cls));
                return [style(".ring").display, style(".arc").stroke,
                  style(".arc").strokeDasharray,
                  icon.querySelector(".badge").innerHTML].join(); }"""
            )
        )
    assert len(drawn) == len(STATUSES)


async def test_an_icon_has_no_title_to_cover_its_words(
    live: tuple[App, str], browser: Browser
) -> None:
    app, base_url = live
    await _seed(app, "web:alpha")
    page = await signed_in(browser, base_url)
    alpha = _row(page, "alpha")
    await expect(alpha.locator(".name")).to_have_attribute("title", "alpha")
    # A title on anything around the icon would show over it too.
    assert await alpha.locator(".icon").evaluate("(i) => !i.closest('[title]')")


async def test_hovering_an_icon_shows_its_words_at_once_and_keeps_them_live(
    live: tuple[App, str], browser: Browser
) -> None:
    app, base_url = live
    await _seed(app, "web:alpha")
    page = await signed_in(browser, base_url)
    await _scripted(page)
    tip, icon = page.locator("#tip"), _icon(page, "alpha")
    await icon.hover()
    await expect(tip).to_have_text("Idle")
    await _say(page, "web:alpha", "error", "error: <b>proxy</b> down")
    await expect(tip).to_have_text("Error: <b>proxy</b> down")
    await _say(page, "web:alpha", "needs_you", "wants to use shell")
    await expect(tip).to_have_text("Needs you: wants to use shell")
    await _say(page, "web:alpha", "idle")
    await expect(tip).to_have_text("Idle")

    await _say(page, "web:alpha", "waiting", "its leader decides")
    await _row(page, "alpha").locator(".name").hover()
    await expect(tip).to_be_hidden()
    await icon.hover()
    assert await tip.is_visible()  # with no delay, unlike a title's
    near = await icon.evaluate(
        """(icon) => { const i = icon.getBoundingClientRect(),
          t = document.getElementById("tip").getBoundingClientRect();
        return [t.left - i.left, t.top - i.bottom]; }"""
    )
    assert abs(near[0]) < 1 and 0 <= near[1] < 12, near


async def test_the_keyboard_shows_an_icons_words_and_escape_hides_them(
    live: tuple[App, str], browser: Browser
) -> None:
    app, base_url = live
    await _seed(app, "web:alpha")
    page = await signed_in(browser, base_url, width=390)
    await _scripted(page)
    await _say(page, "web:alpha", "error", "x")
    tip, opener = page.locator("#tip"), _row(page, "alpha").locator(".open")
    await page.locator("#menu").click()
    await expect(opener).to_be_visible()  # the drawer is out
    await page.keyboard.press("Tab")  # so focus counts as the keyboard's
    await opener.focus()
    await expect(tip).to_have_text("Error: x")
    await page.evaluate("renderBuffers()")  # a redraw keeps it
    await expect(tip).to_be_visible()
    await page.keyboard.press("Escape")
    await expect(tip).to_be_hidden()
    # A tip is not a menu: the one Escape closes the drawer as well.
    await expect(page.locator("body.drawer")).to_have_count(0)

    await page.locator("#menu").click()
    await expect(opener).to_be_visible()  # the drawer is out
    await page.keyboard.press("Tab")
    await opener.focus()
    await expect(tip).to_be_visible()
    await page.keyboard.press("Enter")  # the chat opens and takes the focus
    await expect(tip).to_be_hidden()


async def test_on_a_touch_screen_the_row_menu_says_the_status_first(
    live: tuple[App, str], browser: Browser
) -> None:
    app, base_url = live
    await _seed(app, "web:alpha", "web:beta")
    phone = await _phone(browser, base_url)
    desk = await signed_in(browser, base_url)
    for page in (phone, desk):
        await _scripted(page)
        await _say(page, "web:alpha", "error", "x")

    menu = await _open_menu(phone, "alpha")
    await expect(menu.locator("> :first-child")).to_have_class("words")
    await expect(menu.locator(".words")).to_have_text("Error: x")
    await expect(phone.locator("#tip")).to_be_hidden()
    await phone.keyboard.press("Escape")
    menu = await _open_menu(phone, "beta")
    await expect(menu.locator("> :first-child")).to_have_text("Idle")

    menu = await _open_menu(desk, "alpha")  # a mouse has the tip for it
    await expect(menu.locator(".words")).to_have_count(0)


async def _folded_team(
    app: App,
    browser: Browser,
    base_url: str,
    width: int = 1280,
    statuses: tuple[str, ...] = ("needs_you", "idle", *["error"] * 4),
) -> tuple[Page, Locator]:
    """A folded squad of six, led by lead, with these statuses; and its header."""
    members = ("web:ann", "web:ben", "web:cat", "web:dan", "web:eve")
    await _seed(app, "web:lead", *members, "web:main")
    squad = await _squads(app).insert("crew", "web:lead", made=False)
    for member in members:
        await _squads(app).add_member(squad.id, member, made=False)
    if width == 390:
        page = await _phone(browser, base_url)
    else:
        page = await signed_in(browser, base_url, width)
    await _scripted(page)
    for member, status in zip(("web:lead", *members), statuses, strict=True):
        await _say(page, member, status, "x")
    return page, await _fold(page)


@pytest.mark.parametrize("width", [1280, 390])
async def test_a_folded_squad_shows_three_icons_and_counts_the_rest(
    live: tuple[App, str], browser: Browser, width: int
) -> None:
    app, base_url = live
    page, header = await _folded_team(app, browser, base_url, width)
    icons, rest = header.locator(".icons .icon"), header.locator(".rest")
    await expect(icons).to_have_count(3)  # ann is idle, so she is left out
    await expect(icons.locator(".face")).to_have_text(["l", "b", "c"])
    await expect(rest).to_contain_text("+2")
    await expect(icons.first).to_have_accessible_name("lead: Needs you: x")

    # The fullest header still fits its line, its buttons showing too.
    await page.evaluate(
        """() => { state.squads[0].stopped = true;
          state.squads[0].members.forEach((tk) => unread.add(tk)); renderBuffers(); }"""
    )
    await expect(header.locator(".squad-stopped")).to_be_visible()
    await expect(header.locator(".dot")).to_be_visible()
    assert await header.evaluate("(li) => li.scrollWidth <= li.clientWidth")
    if width == 1280:
        before = await icons.first.bounding_box()
        await header.locator(".squad-name").hover()
        await expect(header.locator(".kill")).to_have_css("opacity", "0.75")
        assert await header.evaluate("(li) => li.scrollWidth <= li.clientWidth")
        # The buttons take the name's room: an icon must not move from under the mouse.
        assert await icons.first.bounding_box() == before

    await _say(page, "web:dan", "idle")
    await _say(page, "web:eve", "idle")
    await expect(rest).to_be_hidden()
    await expect(icons).to_have_count(3)
    await header.locator(".fold").click()
    await expect(icons).to_have_count(0)  # each row shows its own now


async def test_a_folded_squad_never_hides_who_needs_you_behind_its_count(
    live: tuple[App, str], browser: Browser
) -> None:
    app, base_url = live
    statuses = ("idle", "working", "working", "working", "needs_you", "idle")
    _, header = await _folded_team(app, browser, base_url, statuses=statuses)
    icons = header.locator(".icons .icon")
    await expect(icons.locator(".face")).to_have_text(["d", "a", "b"])
    await expect(icons.first).to_have_attribute("data-status", "needs_you")
    await expect(header.locator(".rest")).to_contain_text("+1")


async def test_a_folded_squads_icon_names_its_chat_and_opens_it(
    live: tuple[App, str], browser: Browser
) -> None:
    app, base_url = live
    page, header = await _folded_team(app, browser, base_url)
    tip, ben = page.locator("#tip"), header.locator(".icon").nth(1)
    await ben.hover()
    await expect(tip).to_have_text("ben: Error: x")
    await page.mouse.move(700, 300)
    await expect(tip).to_be_hidden()

    await page.keyboard.press("Tab")
    await ben.focus()
    await expect(tip).to_have_text("ben: Error: x")
    await _say(page, "web:lead", "idle")  # the icons close up, and ben keeps the focus
    await expect(header.locator(".icon").first).to_be_focused()
    await expect(tip).to_have_text("ben: Error: x")
    await page.keyboard.press("Enter")
    await expect(page.locator("#title")).to_have_text("ben")


async def test_a_tip_goes_with_its_chat(
    live: tuple[App, str], browser: Browser
) -> None:
    app, base_url = live
    await _seed(app, "web:alpha")
    page = await signed_in(browser, base_url)
    await _scripted(page)
    await _say(page, "web:alpha", "error", "x")
    await _icon(page, "alpha").hover()
    await expect(page.locator("#tip")).to_be_visible()
    await page.evaluate("forgetChat('web:alpha'); renderBuffers()")
    # main's row slides under the still mouse, and its own hint opens: wait for
    # that, then alpha's words must not be in any open tip
    await expect(page.locator("#tip:popover-open")).to_contain_text("Idle")
    alpha_tip = page.locator("#tip:popover-open", has_text="Error: x")
    await expect(alpha_tip).to_have_count(0)


async def test_clicking_an_icon_opens_its_chat(
    live: tuple[App, str], browser: Browser
) -> None:
    app, base_url = live
    await _seed(app, "web:alpha", "web:beta")
    page = await signed_in(browser, base_url)
    for title in ("alpha", "beta"):
        await _icon(page, title).click()
        await expect(page.locator("#title")).to_have_text(title)


async def test_a_short_turn_does_not_flash_working(
    live: tuple[App, str], browser: Browser
) -> None:
    app, base_url = live
    await _seed(app, "web:alpha")
    page = await signed_in(browser, base_url)
    await _settled(page)
    await _frozen_clock(page)
    icon = _icon(page, "alpha")
    session = await app.cleanup._manager.get_or_create("web:alpha", "web")

    await session.lock.acquire()
    await page.wait_for_function("'web:alpha' in workingTimers")
    await page.evaluate("loadSessions()")  # the list says working, and waits as well
    await page.clock.run_for(900)
    await expect(icon).to_have_attribute("data-status", "idle")
    session.lock.release()
    await page.wait_for_function("!('web:alpha' in workingTimers)")
    await page.clock.run_for(5000)
    await expect(icon).to_have_attribute("data-status", "idle")

    await session.lock.acquire()
    await page.wait_for_function("'web:alpha' in workingTimers")
    await page.clock.run_for(1000)
    await expect(icon).to_have_attribute("data-status", "working")
    session.lock.release()
    await expect(icon).to_have_attribute("data-status", "idle")


async def test_a_deleted_chat_does_not_start_working_later(
    live: tuple[App, str], browser: Browser
) -> None:
    _, base_url = live
    page = await signed_in(browser, base_url)
    await _scripted(page)
    await _frozen_clock(page)
    await _say(page, "web:gone", "working")
    await page.evaluate("forgetChat('web:gone')")
    await page.clock.run_for(2000)
    assert await page.evaluate("'web:gone' in statusOf") is False


@pytest.mark.parametrize("motion", ["no-preference", "reduce"])
async def test_a_working_ring_turns_unless_motion_is_reduced(
    live: tuple[App, str], browser: Browser, motion: str
) -> None:
    app, base_url = live
    await _seed(app, "web:alpha")
    page = await browser.new_page()
    await page.emulate_media(reduced_motion="reduce" if motion == "reduce" else None)
    await login(page, base_url)
    await _scripted(page)
    await _say(page, "web:alpha", "working")
    icon = _icon(page, "alpha")
    await expect(icon).to_have_attribute("data-status", "working")
    turning = await icon.locator(".arc").evaluate("(a) => a.getAnimations().length")
    assert turning == (0 if motion == "reduce" else 1)


# Each colour an icon draws with, and the page or filled row it is drawn on.
CONTRAST = """(icon) => {
  const canvas = document.createElement("canvas").getContext("2d");
  const rgb = (colour) => { canvas.fillStyle = colour; canvas.fillRect(0, 0, 1, 1);
    return [...canvas.getImageData(0, 0, 1, 1).data].slice(0, 3); };
  const light = (c) => { const [r, g, b] = c.map((v) => { v /= 255;
      return v <= .04045 ? v / 12.92 : ((v + .055) / 1.055) ** 2.4; });
    return .2126 * r + .7152 * g + .0722 * b; };
  const ratio = (a, b) => { const [x, y] = [light(a), light(b)].sort((m, n) => n - m);
    return (x + .05) / (y + .05); };
  const style = (cls) => getComputedStyle(icon.querySelector(cls));
  const page = rgb(getComputedStyle(document.documentElement).backgroundColor);
  const filled = icon.closest(".box").classList.contains("on");
  const under = filled ? page.map((v) => 255 - v) : page;
  return {ring: ratio(rgb(style(".arc").stroke), under),
    badge: ratio(rgb(style(".badge").color), rgb(style(".badge").backgroundColor)),
    face: ratio(rgb(style(".face").color), rgb(style(".face").backgroundColor))};
}"""


@pytest.mark.parametrize("scheme", ["light", "dark"])
async def test_an_icon_can_be_made_out_in_both_themes(
    live: tuple[App, str], browser: Browser, scheme: str
) -> None:
    app, base_url = live
    await _seed(app, "web:alpha", "web:beta")
    page = await signed_in(browser, base_url)
    await _scripted(page)
    await page.evaluate("(s) => document.documentElement.dataset.theme = s", scheme)
    # With no transition the colours are read as they end up, not half way.
    await page.emulate_media(reduced_motion="reduce")
    await page.mouse.move(700, 300)
    await _row(page, "alpha").locator(".open").click()
    await page.mouse.move(700, 300)
    for status in (s for s in STATUSES if s != "idle"):
        for title in ("alpha", "beta"):  # on the open chat's filled row, and off it
            await _say(page, f"web:{title}", status)
            icon = _icon(page, title)
            await expect(icon).to_have_attribute("data-status", status)
            seen = await icon.evaluate(CONTRAST)
            assert seen["ring"] >= 3 and seen["badge"] >= 3, (status, title, seen)
            assert seen["face"] >= 4.5, (status, title, seen)


async def test_a_chat_holding_its_turn_shows_working_until_it_ends(
    live: tuple[App, str], browser: Browser
) -> None:
    app, base_url = live
    await _seed(app, "web:alpha")
    page = await signed_in(browser, base_url)
    icon = _icon(page, "alpha")
    session = await app.cleanup._manager.get_or_create("web:alpha", "web")
    await session.lock.acquire()
    await expect(icon).to_have_attribute("data-status", "working")
    session.lock.release()
    await expect(icon).to_have_attribute("data-status", "idle")


async def test_a_failed_turns_error_is_shown_after_a_reload(
    live: tuple[App, str], browser: Browser
) -> None:
    app, base_url = live
    await _seed(app, "web:alpha")
    await app.store.set_error("web:alpha", "error: proxy down")
    page = await signed_in(browser, base_url)
    icon = _icon(page, "alpha")
    await expect(icon).to_have_attribute("data-status", "error")
    await expect(icon).to_have_attribute("data-words", "Error: proxy down")


async def test_a_list_held_across_a_status_push_ends_on_the_newest_status(
    live: tuple[App, str], browser: Browser
) -> None:
    app, base_url = live
    await _seed(app, "web:alpha")
    page = await signed_in(browser, base_url)
    icon = _icon(page, "alpha")
    # The stream's open refetches the list before it says "Connected"; wait it out.
    await expect(page.locator("#conn-label")).to_have_text("Connected")
    await page.evaluate("sessionsLoad")
    fetched, release = asyncio.Event(), asyncio.Event()
    held: list[APIResponse] = []
    requests = 0

    async def stale_then_newer(route: Route) -> None:
        nonlocal requests
        requests += 1
        if not held:  # the first answer predates the error pushed below
            held.append(await route.fetch())
            fetched.set()
            await release.wait()
            await route.fulfill(response=held[0])
            return
        answer = await route.fetch()  # a later answer says what the server now knows
        rows = await answer.json()
        for row in rows:
            if row["thread"] == "web:alpha":
                row["status"], row["reason"] = "needs_you", ""
        await route.fulfill(response=answer, json=rows)

    await page.route("**/sessions", stale_then_newer)
    await page.evaluate("void loadSessions()")  # the chain waits on the held answer
    await fetched.wait()
    await page.evaluate("setStatus('web:alpha', {status: 'error', reason: 'x'})")
    await expect(icon).to_have_attribute("data-status", "error")
    release.set()
    await page.evaluate("sessionsLoad")
    assert requests == 2
    await expect(icon).to_have_attribute("data-status", "needs_you")


async def test_a_failed_read_keeps_the_sidebar(
    live: tuple[App, str], browser: Browser
) -> None:
    app, base_url = live
    await _seed(app, "web:alpha")
    page = await signed_in(browser, base_url)
    await _scripted(page)
    await _say(page, "web:alpha", "error")
    await page.evaluate("loadSessions()")  # rejects if the read's null is not handled
    icon = _icon(page, "alpha")
    await expect(icon).to_have_attribute("data-status", "error")
    await expect(_row(page, "Main")).to_be_visible()
