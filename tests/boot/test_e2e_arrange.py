"""Browser e2e for arranging the sidebar (#628): My order and Latest message, drags by
mouse and by touch, "Move…" by keyboard, and Undo, through Chromium against a real
daemon. Only the LLM is stubbed. Opt-in: marked ``browser`` like the cockpit tests.

Set ``CHIEF_E2E_SHOTS`` to a directory to keep the screenshots.
"""

import json
import os
from datetime import UTC, datetime
from pathlib import Path

import pytest
from playwright.async_api import Browser, CDPSession, Locator, Page, expect
from sqlalchemy import update

from chief.boot.app import App
from chief.persistence.models import SessionRow
from tests.boot.browser import (
    drag_line,
    drag_onto,
    hold_over,
    live_config,
    login,
    serving,
)
from tests.boot.test_e2e_squads import (
    _crew,
    _seed,
    _squad,
    _squads,
    browser,
    live,
    provider,
    signed_in,
)
from tests.fakes import FakeProvider, text_turn

__all__ = ["browser", "live", "provider"]  # fixtures

pytestmark = [
    pytest.mark.browser,
    pytest.mark.timeout(120),
    pytest.mark.asyncio(loop_scope="module"),  # the loop its Chromium runs on
]

# Newest first, as they show with nothing arranged.
CHATS = ("web:main", "web:d", "web:c", "web:b", "web:a")


async def _chats(app: App, *threads: str) -> None:
    """Chats made in this order; Main, there since boot, counts as made last."""
    await _seed(app, *threads)
    async with app.store._factory() as db:
        newest = update(SessionRow).where(SessionRow.thread_key == "web:main")
        await db.execute(newest.values(created_at=datetime.now(UTC)))
        await db.commit()


async def _shows(page: Page, *rows: str) -> None:
    """Wait until the sidebar lists these rows, a squad's header as "#name"."""
    listed: list[str] = []
    for _ in range(100):
        listed = await page.locator("#buflist li").evaluate_all(
            "(all) => all.map(({ dataset: d }) => d.squad ? '#' + d.squad"
            " : d.thread.replace('web:', ''))"
        )
        if listed == list(rows):
            return
        await page.wait_for_timeout(50)
    assert listed == list(rows)


async def _open(app: App, browser: Browser, base_url: str, width: int = 1280) -> Page:
    """Five chats, Main newest and a oldest, on a page that is connected."""
    await _chats(app, *reversed(CHATS))
    page = await signed_in(browser, base_url, width)
    await _ready(page)
    await _shows(page, "main", "d", "c", "b", "a")
    return page


async def _ready(page: Page) -> None:
    await expect(page.locator("#conn-label")).to_have_text("Connected")
    await page.evaluate("() => loadSessions()")


def _chat(page: Page, name: str) -> Locator:
    return page.locator(f'#buflist li[data-thread="web:{name}"]')


async def _undo(page: Page) -> None:
    await page.locator("#toast").get_by_role("button", name="Undo").click()


async def _order(page: Page, base_url: str) -> list[str]:
    listed: list[str] = await (await page.request.get(f"{base_url}/order")).json()
    return listed


async def _members(app: App) -> dict[str, list[str]]:
    return {s.leader: list(s.members) for s in await _squads(app).all()}


async def test_an_order_shows_on_another_page_and_survives_a_restart(
    tmp_path: Path, sock_path: Path, browser: Browser, provider: FakeProvider
) -> None:
    config = live_config(tmp_path, sock_path)
    async with serving(config, provider) as (app, base_url):
        page = await _open(app, browser, base_url)
        other = await signed_in(browser, base_url)
        await _ready(other)
        await drag_line(page, _chat(page, "a"), _chat(page, "c"), "top")
        for each in (page, other):
            await _shows(each, "main", "d", "a", "c", "b")
    async with serving(config, provider) as (_, base_url):
        again = await signed_in(browser, base_url)
        await _shows(again, "main", "d", "a", "c", "b")


async def test_a_new_message_reorders_latest_message_and_not_my_order(
    live: tuple[App, str], browser: Browser, provider: FakeProvider
) -> None:
    app, base_url = live
    provider.route("PING", [text_turn("ok")])
    page = await _open(app, browser, base_url)
    await drag_line(page, _chat(page, "a"), _chat(page, "d"), "top")
    await _shows(page, "main", "a", "d", "c", "b")
    sent = await page.request.post(
        f"{base_url}/send", data={"thread": "web:b", "text": "PING"}
    )
    assert sent.ok
    await expect(_chat(page, "b").locator(".name")).to_have_css("font-weight", "700")
    await _shows(page, "main", "a", "d", "c", "b")

    await page.get_by_text("Latest message").click()
    await _shows(page, "b", "main", "d", "c", "a")
    await page.reload()  # this browser keeps its choice
    await _shows(page, "b", "main", "d", "c", "a")
    await expect(page.get_by_label("Latest message")).to_be_checked()


async def test_a_new_chat_goes_on_top_of_my_order(
    live: tuple[App, str], browser: Browser
) -> None:
    app, base_url = live
    page = await _open(app, browser, base_url)
    await drag_line(page, _chat(page, "a"), _chat(page, "main"), "top")
    await _shows(page, "a", "main", "d", "c", "b")
    await _chat(page, "a").locator(".pin").click()
    await _seed(app, "web:new")
    await page.evaluate("() => loadSessions()")
    await _shows(page, "a", "new", "main", "d", "c", "b")


async def test_a_drag_in_latest_message_moves_one_chat_and_undo_restores_both(
    live: tuple[App, str], browser: Browser
) -> None:
    app, base_url = live
    page = await _open(app, browser, base_url)
    await drag_line(page, _chat(page, "a"), _chat(page, "main"), "top")
    await _shows(page, "a", "main", "d", "c", "b")
    saved = await _order(page, base_url)
    await page.get_by_text("Latest message").click()
    await _shows(page, "main", "d", "c", "b", "a")

    await drag_line(page, _chat(page, "b"), _chat(page, "d"), "top")
    await expect(page.get_by_label("My order")).to_be_checked()
    await _shows(page, "a", "main", "b", "d", "c")
    await _undo(page)
    await expect(page.get_by_label("Latest message")).to_be_checked()
    await _shows(page, "main", "d", "c", "b", "a")
    assert await _order(page, base_url) == saved


async def test_the_first_move_undone_leaves_nothing_arranged(
    live: tuple[App, str], browser: Browser
) -> None:
    app, base_url = live
    page = await _open(app, browser, base_url)
    await drag_line(page, _chat(page, "a"), _chat(page, "d"), "bottom")
    await _shows(page, "main", "d", "a", "c", "b")
    await _undo(page)
    await _shows(page, "main", "d", "c", "b", "a")
    assert await _order(page, base_url) == []


async def test_a_line_across_the_pinned_edge_pins_and_undo_unpins(
    live: tuple[App, str], browser: Browser
) -> None:
    app, base_url = live
    page = await _open(app, browser, base_url)
    await _chat(page, "main").locator(".pin").click()
    pinned = page.locator("#buflist li.pinned")
    await expect(pinned).to_have_count(1)

    await drag_line(page, _chat(page, "b"), _chat(page, "main"), "bottom")
    await expect(pinned).to_have_count(2)
    await _shows(page, "main", "b", "d", "c", "a")
    await _undo(page)
    await expect(pinned).to_have_count(1)
    await _shows(page, "main", "d", "c", "b", "a")

    await drag_line(page, _chat(page, "main"), _chat(page, "a"), "bottom")
    await expect(pinned).to_have_count(0)
    await _shows(page, "d", "c", "b", "a", "main")


async def test_a_box_makes_a_squad_only_after_a_pause_and_undo_unmakes_it(
    live: tuple[App, str], browser: Browser
) -> None:
    app, base_url = live
    page = await _open(app, browser, base_url)
    await _squads(app).set_proxy("web:a", "web:main")

    await hold_over(page, _chat(page, "a"), _chat(page, "c"), 0.5)
    await expect(page.locator("#draglabel")).to_contain_text("Make a squad with c")
    await page.mouse.up()  # too soon
    await expect(page.locator("#draglabel")).to_be_hidden()
    await _ready(page)
    assert await _members(app) == {}
    await expect(page.locator("#title")).to_have_text("Main")  # and it opened nothing

    await drag_onto(page, _chat(page, "a"), _chat(page, "c"))
    toast = page.locator("#toast")
    await expect(toast).to_contain_text("a joined squad-1.")
    await expect(toast).to_contain_text("no longer has a proxy")
    assert await _members(app) == {"web:c": ["web:a"]}
    async with page.expect_response(lambda r: r.url.endswith("/proxy")):
        await _undo(page)
    assert await _members(app) == {}
    assert await _squads(app).proxies() == {"web:a": "web:main"}


@pytest.mark.parametrize(
    ("target", "members"),
    [
        ("name", ["web:a", "web:d", "web:c"]),
        ("leader", ["web:c", "web:a", "web:d"]),
        ("member", ["web:a", "web:c", "web:d"]),
    ],
)
async def test_a_chat_joins_a_squad_where_it_is_dropped(
    live: tuple[App, str], browser: Browser, target: str, members: list[str]
) -> None:
    app, base_url = live
    page = await _squad_page(app, browser, base_url)
    onto = {"name": _squad(page, "crew"), "leader": _chat(page, "beta")}
    await drag_onto(page, _chat(page, "c"), onto.get(target, _chat(page, "a")))
    await expect(page.locator("#toast")).to_contain_text("c joined crew.")
    assert await _members(app) == {"web:beta": members}
    await _undo(page)
    await expect(page.locator("#buflist li.member")).to_have_count(2)
    assert await _members(app) == {"web:beta": ["web:a", "web:d"]}


async def _squad_page(app: App, browser: Browser, base_url: str) -> Page:
    """Main, c, then the squad crew: beta, a and d."""
    await _chats(app, "web:a", "web:d", "web:beta", "web:c", "web:main")
    squad = await _squads(app).insert("crew", "web:beta", False, ("web:a", False))
    await _squads(app).add_member(squad.id, "web:d", made=False)
    page = await signed_in(browser, base_url)
    await _ready(page)
    await _shows(page, "main", "c", "#crew", "beta", "a", "d")
    return page


@pytest.mark.parametrize("view", ["My order", "Latest message"])
async def test_a_member_is_reordered_in_both_views_and_undo_puts_it_back(
    live: tuple[App, str], browser: Browser, view: str
) -> None:
    app, base_url = live
    page = await _squad_page(app, browser, base_url)
    await page.get_by_text(view).click()
    await drag_line(page, _chat(page, "d"), _chat(page, "a"), "top")
    await _shows(page, "main", "c", "#crew", "beta", "d", "a")
    await expect(page.get_by_label(view)).to_be_checked()
    assert await _members(app) == {"web:beta": ["web:d", "web:a"]}
    await _undo(page)
    await _shows(page, "main", "c", "#crew", "beta", "a", "d")


async def test_a_member_goes_out_to_a_line_and_no_undo_is_offered(
    live: tuple[App, str], browser: Browser
) -> None:
    app, base_url = live
    page = await _squad_page(app, browser, base_url)
    await drag_line(page, _chat(page, "a"), _chat(page, "c"), "top")
    await _shows(page, "main", "a", "c", "#crew", "beta", "d")
    await expect(page.locator("#toast")).to_be_hidden()

    # In Latest message it only leaves: the view stays, and no order is saved.
    saved = await _order(page, base_url)
    await page.get_by_text("Latest message").click()
    await drag_line(page, _chat(page, "d"), _chat(page, "main"), "top")
    await page.locator("#ask").get_by_role("button", name="Take out").click()
    await expect(page.locator("#buflist li.squad")).to_have_count(0)
    await expect(page.get_by_label("Latest message")).to_be_checked()
    assert await _order(page, base_url) == saved


async def test_a_leader_dropped_outside_is_asked_who_leads_next(
    live: tuple[App, str], browser: Browser
) -> None:
    app, base_url = live
    page = await _squad_page(app, browser, base_url)
    await drag_line(page, _chat(page, "beta"), _chat(page, "main"), "top")
    dialog = page.locator("#squad-ask")
    await expect(dialog).to_be_visible()
    await dialog.locator("#sq-ok").click()  # the default: the first member
    await _shows(page, "beta", "main", "c", "#crew", "a", "d")
    assert await _members(app) == {"web:a": ["web:d"]}


async def test_a_chat_dropped_at_its_own_squads_edge_stays_there_once_that_is_gone(
    live: tuple[App, str], browser: Browser
) -> None:
    app, base_url = live
    await _chats(app, "web:c", "web:alpha", "web:beta", "web:main")
    await _crew(app)
    page = await signed_in(browser, base_url)
    await _ready(page)
    await _shows(page, "main", "#crew", "beta", "alpha", "c")
    await drag_line(page, _chat(page, "alpha"), _squad(page, "crew"), "top")
    await page.locator("#ask").get_by_role("button", name="Take out").click()
    await _shows(page, "main", "alpha", "beta", "c")


@pytest.mark.parametrize("where", ["line", "box"])
async def test_the_last_member_asks_first_and_no_changes_nothing(
    live: tuple[App, str], browser: Browser, where: str
) -> None:
    app, base_url = live
    await _chats(app, "web:alpha", "web:beta", "web:main")
    await _crew(app)
    page = await signed_in(browser, base_url)
    await _ready(page)
    posts: list[str] = []
    page.on("request", lambda r: posts.append(r.url) if r.method == "POST" else None)

    if where == "box":
        await drag_onto(page, _chat(page, "alpha"), page.locator("#dragout"))
    else:
        await drag_line(page, _chat(page, "alpha"), _chat(page, "main"), "top")
    ask = page.locator("#ask")
    await expect(ask).to_contain_text("last member")
    await ask.get_by_role("button", name="Cancel").click()
    await expect(ask).to_be_hidden()
    await _shows(page, "main", "#crew", "beta", "alpha")
    assert not [url for url in posts if "/squads" in url or "/order" in url]
    assert await _members(app) == {"web:beta": ["web:alpha"]}


async def _choose_place(page: Page, name: str, key: str, place: str) -> None:
    """Start "Move…" on a chat and press an arrow key until it says this place."""
    said = await _start_move(page, name)
    for _ in range(20):
        if await said.text_content() == place:
            break
        await page.keyboard.press(key)
    await expect(said).to_have_text(place)


async def _open_drop(page: Page, name: str, how: str, place: str) -> Locator:
    """Get a member's drop ready to be made: its place in "Move…", or its menu item."""
    if how == "move":
        await _choose_place(page, name, "ArrowDown", place)
        return page.locator("#move-drop")
    await _chat(page, name).hover()
    await _chat(page, name).locator(".more").click()
    return page.locator("#rowmenu").get_by_role("button", name=place, exact=True)


async def _leaves(page: Page, base_url: str, session: str, left: list[str]) -> None:
    """Take a member out behind the page's back, and wait until the page has heard."""
    gone = await page.request.post(
        f"{base_url}/squads/remove", data={"squad": "crew", "session": session}
    )
    assert gone.ok
    await page.wait_for_function(
        "(left) => JSON.stringify(state.squads.map((g) => g.members)) === left",
        arg=json.dumps([left] if left else [], separators=(",", ":")),
    )


@pytest.mark.parametrize("how", ["move", "menu"])
async def test_a_member_that_became_the_last_one_meanwhile_still_asks_first(
    live: tuple[App, str], browser: Browser, how: str
) -> None:
    app, base_url = live
    page = await _squad_page(app, browser, base_url)
    drop = await _open_drop(page, "d", how, "Take out of crew")
    await _leaves(page, base_url, "web:a", ["web:d"])
    await drop.click()
    ask = page.locator("#ask")
    await expect(ask).to_contain_text("last member")
    await ask.get_by_role("button", name="Cancel").click()
    assert await _members(app) == {"web:beta": ["web:d"]}


async def test_undoing_a_join_asks_first_once_the_others_left_meanwhile(
    live: tuple[App, str], browser: Browser
) -> None:
    app, base_url = live
    page = await _squad_page(app, browser, base_url)
    await drag_onto(page, _chat(page, "c"), _squad(page, "crew"))
    await expect(page.locator("#toast")).to_contain_text("c joined crew.")
    await _leaves(page, base_url, "web:a", ["web:d", "web:c"])
    await _leaves(page, base_url, "web:d", ["web:c"])
    await _undo(page)
    ask = page.locator("#ask")
    await expect(ask).to_contain_text("last member")
    await ask.get_by_role("button", name="Cancel").click()
    assert await _members(app) == {"web:beta": ["web:c"]}


@pytest.mark.parametrize("place", ["Take out of crew", "Place above a in crew"])
async def test_a_drop_of_a_member_that_left_meanwhile_says_so(
    live: tuple[App, str], browser: Browser, place: str
) -> None:
    app, base_url = live
    page = await _squad_page(app, browser, base_url)
    key = "ArrowDown" if place.startswith("Take") else "ArrowUp"
    await _choose_place(page, "d", key, place)
    await _leaves(page, base_url, "web:d", ["web:a"])
    posts: list[str] = []
    page.on("request", lambda r: posts.append(r.url) if r.method == "POST" else None)
    await page.keyboard.press("Enter")
    await expect(page.locator("#toast")).to_contain_text("no longer in that squad")
    assert posts == []


async def test_a_squad_moves_whole_by_its_name(
    live: tuple[App, str], browser: Browser
) -> None:
    app, base_url = live
    page = await _squad_page(app, browser, base_url)
    await drag_line(page, _squad(page, "crew"), _chat(page, "main"), "top")
    await _shows(page, "#crew", "beta", "a", "d", "main", "c")
    await expect(page.locator("#title")).to_have_text("Main")  # its page did not open
    await _undo(page)
    await _shows(page, "main", "c", "#crew", "beta", "a", "d")


async def test_a_refused_drop_shows_why_on_the_label_and_sends_nothing(
    live: tuple[App, str], browser: Browser
) -> None:
    app, base_url = live
    page = await _open(app, browser, base_url)
    await hold_over(page, _chat(page, "main"), _chat(page, "a"), 0.5)
    label = page.locator("#draglabel")
    await expect(label).to_contain_text("it can lead a squad but can't be a member")
    await expect(_chat(page, "a")).to_have_attribute("data-drop", "no")
    await page.mouse.up()
    await expect(label).to_be_hidden()
    await expect(page.locator("#toast")).to_contain_text("can't be a member")
    assert await _members(app) == {}


async def test_escape_ends_a_drag_where_it_began(
    live: tuple[App, str], browser: Browser
) -> None:
    app, base_url = live
    page = await _open(app, browser, base_url)
    await hold_over(page, _chat(page, "a"), _chat(page, "main"), 0.1)
    await page.keyboard.press("Escape")
    await expect(page.locator("#draglabel")).to_be_hidden()
    await page.mouse.up()
    await _ready(page)
    assert await _order(page, base_url) == []


async def test_escape_then_release_on_the_same_row_opens_nothing(
    live: tuple[App, str], browser: Browser
) -> None:
    app, base_url = live
    page = await _open(app, browser, base_url)
    row = _chat(page, "a")
    await hold_over(page, row, _chat(page, "main"), 0.1)
    await page.keyboard.press("Escape")
    await row.hover()
    await page.mouse.up()
    await _ready(page)
    await expect(page.locator("#title")).to_have_text("Main")
    assert await _order(page, base_url) == []
    await row.locator(".open").click()  # the next click counts again
    await expect(page.locator("#title")).to_have_text("a")


class _Finger:
    """One finger on a page: Playwright's own touch can only tap."""

    def __init__(self, cdp: CDPSession) -> None:
        self._cdp = cdp

    async def _send(self, kind: str, *points: dict[str, float]) -> None:
        event = {"type": kind, "touchPoints": list(points)}
        await self._cdp.send("Input.dispatchTouchEvent", event)

    async def down(self, row: Locator) -> tuple[float, float]:
        box = await row.bounding_box()
        assert box
        x, y = box["x"] + 60, box["y"] + box["height"] / 2
        await self._send("touchStart", {"x": x, "y": y})
        return x, y

    async def to(self, row: Locator, at: float) -> None:
        box = await row.bounding_box()
        assert box
        y = box["y"] + box["height"] * at
        for off in (12, 6, 0):
            await self._send("touchMove", {"x": box["x"] + 60, "y": y + off})

    async def by(self, start: tuple[float, float], down: float) -> None:
        for step in range(1, 9):
            y = start[1] + down * step / 8
            await self._send("touchMove", {"x": start[0], "y": y})

    async def up(self) -> None:
        await self._send("touchEnd")


async def _phone(
    app: App, browser: Browser, base_url: str, *extra: str
) -> tuple[Page, _Finger]:
    await _chats(app, *extra, *reversed(CHATS))
    page = await browser.new_page(
        viewport={"width": 390, "height": 700}, has_touch=True, is_mobile=True
    )
    await login(page, base_url)
    await _ready(page)
    await page.locator("#menu").tap()
    await page.wait_for_function("() => document.getAnimations().length === 0")
    return page, _Finger(await page.context.new_cdp_session(page))


async def test_by_touch_a_held_chat_moves_and_undo_is_in_reach(
    live: tuple[App, str], browser: Browser
) -> None:
    app, base_url = live
    page, finger = await _phone(app, browser, base_url)
    await finger.down(_chat(page, "a"))
    await expect(page.locator("#dragghost")).to_be_visible()
    await finger.to(_chat(page, "d"), 0.1)
    await expect(_chat(page, "d")).to_have_attribute("data-drop", "top")
    await finger.up()
    await _shows(page, "main", "a", "d", "c", "b")
    await expect(page.locator("#buffers")).to_be_visible()
    await page.locator("#toast").get_by_role("button", name="Undo").tap()
    await _shows(page, "main", "d", "c", "b", "a")


async def test_by_touch_a_held_chat_makes_a_squad(
    live: tuple[App, str], browser: Browser
) -> None:
    app, base_url = live
    page, finger = await _phone(app, browser, base_url)
    await finger.down(_chat(page, "a"))
    await expect(page.locator("#dragghost")).to_be_visible()
    await finger.to(_chat(page, "c"), 0.5)
    await expect(_chat(page, "c")).to_have_attribute("data-drop", "ready")
    await finger.up()
    await _shows(page, "main", "d", "#squad-1", "c", "a", "b")
    assert await _members(app) == {"web:c": ["web:a"]}


async def test_by_touch_moving_before_the_hold_scrolls(
    live: tuple[App, str], browser: Browser
) -> None:
    app, base_url = live
    many = [f"web:x{n}" for n in range(20)]
    page, finger = await _phone(app, browser, base_url, *many)
    start = await finger.down(_chat(page, "a"))
    await finger.by(start, -120)
    await page.wait_for_function(
        "() => document.getElementById('buflist').scrollTop > 40"
    )
    await expect(page.locator("#draglabel")).to_be_hidden()
    await finger.up()
    assert await _order(page, base_url) == []


async def _start_move(page: Page, name: str) -> Locator:
    await _chat(page, name).locator(".more").click()
    await page.locator("#rowmenu").get_by_role("button", name="Move…").focus()
    await page.keyboard.press("Enter")
    said = page.locator("#movesay")
    await expect(said).to_contain_text("Up and down arrows")
    return said


@pytest.mark.parametrize("motion", ["no-preference", "reduce"])
async def test_by_keyboard_a_chat_moves_and_makes_a_squad(
    live: tuple[App, str], browser: Browser, motion: str
) -> None:
    app, base_url = live
    page = await _open(app, browser, base_url)
    await page.emulate_media(reduced_motion="reduce" if motion == "reduce" else None)
    said = await _start_move(page, "c")
    await page.keyboard.press("ArrowUp")
    await expect(said).to_have_text("Make a squad with d. d leads it")
    await expect(_chat(page, "d")).to_have_attribute("data-drop", "ready")
    outline = "(li) => getComputedStyle(li, '::after').borderTopStyle"
    assert await _chat(page, "d").evaluate(outline) == "solid"
    await page.keyboard.press("ArrowUp")
    await expect(said).to_have_text("Move below Main")
    await page.keyboard.press("Enter")
    await _shows(page, "main", "c", "d", "b", "a")
    await expect(_chat(page, "c").locator(".more")).to_be_focused()

    said = await _start_move(page, "a")
    await page.keyboard.press("ArrowUp")
    await expect(said).to_have_text("Make a squad with b. b leads it")
    await page.keyboard.press("ArrowUp")
    await expect(said).to_have_text("Move below d")
    await page.keyboard.press("ArrowUp")
    await expect(said).to_have_text("Make a squad with d. d leads it")
    await page.keyboard.press("Enter")
    await _shows(page, "main", "c", "#squad-1", "d", "a", "b")


async def test_by_keyboard_a_squad_moves_from_its_menu(
    live: tuple[App, str], browser: Browser
) -> None:
    app, base_url = live
    page = await _squad_page(app, browser, base_url)
    more = _squad(page, "crew").locator(".more")
    await expect(more).to_have_css("opacity", "0")  # a mouse drags instead
    await _squad(page, "crew").locator(".squad-name").focus()
    await page.keyboard.press("Tab")
    while not await more.evaluate("(button) => button === document.activeElement"):
        await page.keyboard.press("Tab")
    await expect(more).to_have_css("opacity", "0.75")
    await page.keyboard.press("Enter")
    await page.locator("#rowmenu").get_by_role("button", name="Move…").focus()
    await page.keyboard.press("Enter")
    await page.keyboard.press("ArrowUp")
    await page.keyboard.press("Enter")
    await _shows(page, "main", "#crew", "beta", "a", "d", "c")
    await expect(more).to_be_focused()


async def test_escape_leaves_a_keyboard_move_and_only_that(
    live: tuple[App, str], browser: Browser
) -> None:
    app, base_url = live
    page, _ = await _phone(app, browser, base_url)
    said = await _start_move(page, "c")
    await page.keyboard.press("ArrowDown")
    await page.keyboard.press("Escape")
    await expect(said).to_have_text("Not moved.")
    await expect(page.locator("#draglabel")).to_be_hidden()
    await expect(page.locator("#buffers")).to_be_visible()  # the drawer stays open
    assert await _order(page, base_url) == []

    # Without a keyboard, the bar's buttons go through the same places.
    await _start_move(page, "c")
    bar = page.locator("#movebar")
    for name in ("Up", "Up", "Drop here"):
        await bar.get_by_role("button", name=name).tap()
    await _shows(page, "main", "c", "d", "b", "a")


@pytest.mark.parametrize("theme", ["light", "dark"])
@pytest.mark.parametrize("width", [1280, 390])
async def test_a_drag_fits_the_window_in_both_themes(
    live: tuple[App, str], browser: Browser, width: int, theme: str
) -> None:
    """Keeps screenshots of a drag and its undo when CHIEF_E2E_SHOTS is set."""
    app, base_url = live
    page = await _squad_page(app, browser, base_url)
    await page.set_viewport_size({"width": width, "height": 760})
    await page.evaluate("(t) => { document.documentElement.dataset.theme = t; }", theme)
    if width == 390:
        await page.locator("#menu").click()

    async def shot(name: str) -> None:
        await page.wait_for_function("() => document.getAnimations().length === 0")
        if folder := os.environ.get("CHIEF_E2E_SHOTS"):
            path = f"{folder}/arrange-{name}-{width}-{theme}.png"
            await page.screenshot(path=path)

    await page.wait_for_function("() => document.getAnimations().length === 0")
    switch = page.locator("#view")
    assert await switch.evaluate("(n) => n.scrollWidth <= n.clientWidth + 1")
    await hold_over(page, _chat(page, "a"), _chat(page, "c"), 0.1)
    await expect(_chat(page, "c").locator(".pin")).to_be_hidden()  # not as if hovered
    label = await page.locator("#draglabel").bounding_box()
    assert label and label["x"] + label["width"] <= width
    await shot("line")
    await page.mouse.up()
    await _shows(page, "main", "a", "c", "#crew", "beta", "d")
    await hold_over(page, _chat(page, "c"), _squad(page, "crew"), 0.5)
    await expect(_squad(page, "crew")).to_have_attribute("data-drop", "ready")
    await shot("box")
    await page.mouse.up()
    await expect(page.locator("#toast")).to_contain_text("c joined crew.")
    await expect(page.locator("#toast").get_by_role("button")).to_be_visible()
    await shot("undo")
