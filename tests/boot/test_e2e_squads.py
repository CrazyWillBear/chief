"""Browser e2e for squads in the sidebar (#442): drags, the take-out zone, the row
menu and the dialogs, through Chromium against a real daemon. Only the LLM is
stubbed. Opt-in: marked ``browser`` like the cockpit tests.
"""

import asyncio
import json
import re
import time
from collections.abc import AsyncIterator, Awaitable, Callable
from pathlib import Path
from typing import Any
from uuid import uuid4

import pytest
import pytest_asyncio
from playwright.async_api import (
    Browser,
    Locator,
    Page,
    Route,
    expect,
)

from chief.boot.app import App
from chief.persistence.board import BoardStore
from chief.persistence.models import SquadPostRow
from chief.persistence.squads import SquadStore
from chief.persistence.tasks import SquadTask, TaskNote
from tests.boot.browser import drag_onto, live_config, login, serving, wait_for
from tests.fakes import FakeProvider, text_turn, tool_turn
from tests.squads.test_repo_git import make_repo

pytestmark = [
    pytest.mark.browser,
    pytest.mark.timeout(120),
    pytest.mark.asyncio(loop_scope="module"),  # the loop its Chromium runs on
]


@pytest.fixture
def provider() -> FakeProvider:
    """The scripted model: a test routes the turns it expects before they run."""
    return FakeProvider([])


@pytest_asyncio.fixture(loop_scope="module")
async def live(
    tmp_path: Path, sock_path: Path, provider: FakeProvider
) -> AsyncIterator[tuple[App, str]]:
    """A live daemon serving the web UI on localhost. Yields (app, base_url)."""
    async with serving(live_config(tmp_path, sock_path), provider) as served:
        yield served


@pytest_asyncio.fixture(loop_scope="module")
async def browser(chromium: Browser) -> AsyncIterator[Browser]:
    """The file's Chromium, with nothing open.

    ``new_page`` gives each page a context of its own, so its cookies, storage
    and cache are new; closing the contexts leaves no page to the next test.
    """
    yield chromium
    for context in chromium.contexts:
        # A route handler cut off mid-request would raise in the next test instead.
        await context.unroute_all(behavior="ignoreErrors")
        for page in context.pages:
            await page.unroute_all(behavior="ignoreErrors")
        await context.close()


async def signed_in(
    browser: Browser, base_url: str, width: int = 1280, height: int = 800
) -> Page:
    page = await browser.new_page(viewport={"width": width, "height": height})
    await login(page, base_url)
    return page


async def _seed(app: App, *threads: str) -> None:
    for thread in threads:
        await app.store.ensure_session(thread, "web")


def _squads(app: App) -> SquadStore:
    return SquadStore(app.store._factory)


async def _posts(app: App, *said: tuple[str | None, str]) -> None:
    """Store posts in crew's group chat, each (author, text), a minute apart. The
    owner's author is None. Nobody is woken, and an open page is not told."""
    board = BoardStore(app.store._factory)
    [crew] = [s for s in await _squads(app).all() if s.name == "crew"]
    for number, (author, text) in enumerate(said):
        post = SquadPostRow(
            key=f"p-{uuid4().hex[:8]}",
            squad_id=crew.id,
            author=author,
            label="peer",
            text=f"header\n{text}",  # the page shows what follows the header
            created_at=time.time() - 60 * (len(said) - number),
        )
        await board.insert(post, {})


async def _crew(
    app: App,
    *,
    made: bool = False,
    member: tuple[str, bool] | None = ("web:alpha", False),
) -> None:
    """Store the squad crew, led by beta, with alpha as its member by default."""
    await _squads(app).insert("crew", "web:beta", made=made, member=member)


def _row(page: Page, title: str) -> Locator:
    return page.locator("#buflist li", has_text=title).first


def _squad(page: Page, name: str) -> Locator:
    return page.locator("#buflist li.squad", has_text=name)


async def _tab(page: Page, name: str) -> None:
    """Opens one of the tabs of the squad's panel."""
    await page.get_by_role("tab", name=name).click()


async def _open_squad(page: Page, name: str = "crew") -> None:
    """Open a squad, and its side panel where that is shut."""
    await _squad(page, name).locator(".squad-name").click()
    if await page.locator("#chat-panel").is_hidden():
        await page.locator("#policy-btn").click()


async def _open_menu(page: Page, title: str) -> Locator:
    """Open a row's menu from its ⋯ button; returns the menu."""
    await _row(page, title).locator(".more").click()
    menu = page.locator("#rowmenu")
    await expect(menu).to_be_visible()
    return menu


async def _drop_on_take_out(page: Page, source: Locator) -> None:
    await drag_onto(page, source, page.locator("#dragout"))


async def test_dragging_a_chat_onto_another_makes_a_squad_led_by_the_one_dropped_on(
    live: tuple[App, str], browser: Browser
) -> None:
    app, base_url = live
    await _seed(app, "web:alpha", "web:beta")
    page = await signed_in(browser, base_url)
    await drag_onto(page, _row(page, "alpha"), _row(page, "beta"))

    header = page.locator("#buflist li.squad")
    await expect(header).to_have_count(1)
    [squad] = await _squads(app).all()
    assert (squad.leader, list(squad.members)) == ("web:beta", ["web:alpha"])
    await expect(header).to_contain_text(squad.name)


async def test_dropping_a_chat_on_a_squads_header_adds_it_under_the_leader(
    live: tuple[App, str], browser: Browser
) -> None:
    app, base_url = live
    await _seed(app, "web:alpha", "web:beta", "web:gamma")
    await _crew(app)
    page = await signed_in(browser, base_url)
    await drag_onto(page, _row(page, "gamma"), _squad(page, "crew"))

    await expect(page.locator("#buflist li.member")).to_have_count(2)
    [squad] = await _squads(app).all()
    assert list(squad.members) == ["web:alpha", "web:gamma"]
    threads = await page.locator("#buflist li[data-thread]").evaluate_all(
        "(rows) => rows.map((li) => li.dataset.thread)"
    )
    squad_rows = [t for t in threads if t != "web:main"]
    assert squad_rows == ["web:beta", "web:alpha", "web:gamma"]


async def test_dropping_a_member_on_the_take_out_zone_takes_it_out(
    live: tuple[App, str], browser: Browser
) -> None:
    app, base_url = live
    await _seed(app, "web:alpha", "web:beta")
    await _crew(app)
    page = await signed_in(browser, base_url)
    await _drop_on_take_out(page, _row(page, "alpha"))
    await page.locator("#ask").get_by_role("button", name="Take out").click()

    # a squad with no member left is dissolved: beta is a plain chat again
    await expect(_squad(page, "crew")).to_have_count(0)
    assert await _squads(app).all() == []
    await expect(_row(page, "beta")).to_be_visible()


async def test_dragging_the_leader_out_asks_who_leads_the_rest(
    live: tuple[App, str], browser: Browser
) -> None:
    app, base_url = live
    await _seed(app, "web:alpha", "web:beta")
    await _crew(app)
    page = await signed_in(browser, base_url)
    await _drop_on_take_out(page, _row(page, "beta"))

    dialog = page.locator("#squad-ask")
    await expect(dialog).to_be_visible()
    await expect(page.locator("#sq-title")).to_contain_text("beta")
    await dialog.locator("#sq-ok").click()  # the default: promote the first member

    await expect(dialog).not_to_be_visible()
    await expect(_row(page, "alpha").locator(".open > .sr")).to_contain_text(
        "Squad leader"
    )
    [squad] = await _squads(app).all()
    assert (squad.leader, list(squad.members)) == ("web:alpha", [])


async def test_a_leader_with_no_one_else_is_asked_without_a_promotion(
    live: tuple[App, str], browser: Browser
) -> None:
    app, base_url = live
    await _seed(app, "web:beta")
    await _crew(app, member=None)
    page = await signed_in(browser, base_url)
    await _drop_on_take_out(page, _row(page, "beta"))

    dialog = page.locator("#squad-ask")
    await expect(dialog).to_be_visible()
    await expect(dialog.locator("input[value=promote]")).to_be_disabled()
    await expect(dialog.locator("input[value=create]")).to_be_checked()
    await dialog.get_by_label("Name").fill("lead2")
    await dialog.locator("#sq-ok").click()

    await expect(dialog).not_to_be_visible()
    await expect(_row(page, "lead2").locator(".open > .sr")).to_contain_text(
        "Squad leader"
    )
    [squad] = await _squads(app).all()
    assert (squad.leader, list(squad.members)) == ("web:lead2", [])


async def test_a_leader_can_be_replaced_by_a_new_session_with_no_model_or_effort(
    live: tuple[App, str], browser: Browser
) -> None:
    app, base_url = live
    await _seed(app, "web:alpha", "web:beta")
    await _crew(app)
    page = await signed_in(browser, base_url)
    await _drop_on_take_out(page, _row(page, "beta"))

    dialog = page.locator("#squad-ask")
    await expect(dialog).to_be_visible()
    await dialog.locator("input[value=create]").check()
    await dialog.get_by_label("Name").fill("lead2")
    await dialog.locator("#sq-ok").click()

    await expect(dialog).not_to_be_visible()
    await expect(_row(page, "lead2").locator(".open > .sr")).to_contain_text(
        "Squad leader"
    )
    [squad] = await _squads(app).all()
    assert (squad.leader, list(squad.members)) == ("web:lead2", ["web:alpha"])
    await expect(_row(page, "beta")).to_be_visible()


async def test_cancelling_a_squad_dialog_changes_nothing_even_after_an_ok(
    live: tuple[App, str], browser: Browser
) -> None:
    app, base_url = live
    await _seed(app, "web:alpha", "web:beta")
    await _crew(app)
    page = await signed_in(browser, base_url)
    dialog = page.locator("#squad-ask")

    await _squad(page, "crew").locator(".add").click()
    await dialog.get_by_label("Name").fill("delta")
    await dialog.locator("#sq-ok").click()
    await expect(page.locator("#buflist li.member", has_text="delta")).to_have_count(1)

    await _squad(page, "crew").locator(".kill").click()
    await expect(dialog).to_be_visible()
    await dialog.locator("#sq-cancel").click()
    await expect(dialog).not_to_be_visible()
    assert [s.name for s in await _squads(app).all()] == ["crew"]

    await _squad(page, "crew").locator(".kill").click()
    await expect(dialog).to_be_visible()
    await page.keyboard.press("Escape")
    await expect(dialog).not_to_be_visible()
    assert [s.name for s in await _squads(app).all()] == ["crew"]
    await expect(_squad(page, "crew")).to_have_count(1)


async def test_deleting_a_leader_with_members_asks_who_leads_the_rest(
    live: tuple[App, str], browser: Browser
) -> None:
    app, base_url = live
    await _seed(app, "web:alpha", "web:beta")
    await _crew(app, made=True)
    page = await signed_in(browser, base_url)
    await _row(page, "beta").locator(".kill").click()

    dialog = page.locator("#squad-ask")
    await expect(dialog).to_be_visible()
    await dialog.get_by_label("Delete the squad").check()
    await dialog.locator("#sq-ok").click()

    await expect(_row(page, "beta")).to_have_count(0)
    assert await _squads(app).all() == []
    await expect(_row(page, "alpha")).to_be_visible()


async def test_deleting_a_squad_keeps_its_chats_unless_the_box_is_ticked(
    live: tuple[App, str], browser: Browser
) -> None:
    app, base_url = live
    await _seed(app, "web:alpha", "web:beta")
    await _crew(app, made=True, member=("web:alpha", True))
    page = await signed_in(browser, base_url)
    await _squad(page, "crew").locator(".kill").click()

    dialog = page.locator("#squad-ask")
    await expect(dialog).to_be_visible()
    await expect(
        dialog.get_by_label("Delete the chats made for this squad")
    ).not_to_be_checked()
    await dialog.locator("#sq-ok").click()

    await expect(page.locator("#buflist li.squad")).to_have_count(0)
    assert await _squads(app).all() == []
    await expect(_row(page, "beta")).to_be_visible()
    await expect(_row(page, "alpha")).to_be_visible()


async def test_deleting_a_squad_with_the_box_ticked_deletes_the_chats_made_for_it(
    live: tuple[App, str], browser: Browser
) -> None:
    app, base_url = live
    await _seed(app, "web:alpha", "web:beta")
    await _crew(app, made=True, member=("web:alpha", True))
    page = await signed_in(browser, base_url)
    await _squad(page, "crew").locator(".kill").click()

    dialog = page.locator("#squad-ask")
    await dialog.get_by_label("Delete the chats made for this squad").check()
    await dialog.locator("#sq-ok").click()

    await expect(_row(page, "beta")).to_have_count(0)
    await expect(_row(page, "alpha")).to_have_count(0)
    assert await _squads(app).all() == []


async def test_new_session_in_a_squad_asks_for_its_name_model_and_effort(
    live: tuple[App, str], browser: Browser
) -> None:
    app, base_url = live
    await _seed(app, "web:alpha", "web:beta")
    await _crew(app, member=None)
    page = await signed_in(browser, base_url)
    await _squad(page, "crew").locator(".add").click()

    dialog = page.locator("#squad-ask")
    await expect(dialog).to_be_visible()
    await dialog.get_by_label("Name").fill("delta")
    await dialog.get_by_label("Model").fill("test-model")
    await dialog.get_by_label("Effort").fill("low")
    await dialog.locator("#sq-ok").click()

    await expect(page.locator("#buflist li.member", has_text="delta")).to_have_count(1)
    [squad] = await _squads(app).all()
    assert list(squad.members) == ["web:delta"]


async def test_a_new_session_cannot_take_the_name_of_an_existing_chat(
    live: tuple[App, str], browser: Browser
) -> None:
    app, base_url = live
    await _seed(app, "web:alpha", "web:beta")
    await _crew(app, member=None)
    page = await signed_in(browser, base_url)
    await _squad(page, "crew").locator(".add").click()

    dialog = page.locator("#squad-ask")
    await expect(dialog).to_be_visible()
    await dialog.get_by_label("Name").fill("alpha")
    await dialog.locator("#sq-ok").click()

    await expect(dialog).to_be_visible()
    message = await dialog.get_by_label("Name").evaluate("(e) => e.validationMessage")
    assert message
    assert [s.name for s in await _squads(app).all()] == ["crew"]


async def _tab_to(page: Page, target: Locator) -> None:
    """Press Tab until ``target`` has focus; bounded, so a miss fails, not hangs."""
    for _ in range(10):
        if await target.evaluate("(el) => el === document.activeElement"):
            return
        await page.keyboard.press("Tab")
    raise AssertionError(f"Tab never reached {target}")


async def _choose(page: Page, title: str, label: str, *, keyboard: bool) -> None:
    """Pick a row's menu item by its label: with the mouse, or from the keyboard alone
    (Tab to the row's ⋯, Enter to open it, Tab to the item, Enter to take it)."""
    if not keyboard:
        menu = await _open_menu(page, title)
        await menu.get_by_role("button", name=label).click()
        return
    await _row(page, title).locator(".open").focus()
    await _tab_to(page, _row(page, title).locator(".more"))
    await page.keyboard.press("Enter")
    await _tab_to(page, page.locator("#rowmenu").get_by_role("button", name=label))
    await page.keyboard.press("Enter")


@pytest.mark.parametrize("keyboard", [False, True], ids=["mouse", "keyboard"])
async def test_the_row_menu_makes_each_move_a_drag_makes(
    live: tuple[App, str], browser: Browser, keyboard: bool
) -> None:
    app, base_url = live
    await _seed(app, "web:alpha", "web:beta", "web:gamma")
    await _crew(app)
    page = await signed_in(browser, base_url)

    await _choose(page, "gamma", "Add to crew", keyboard=keyboard)
    await expect(page.locator("#buflist li.member", has_text="gamma")).to_have_count(1)
    [crew] = await _squads(app).all()
    assert list(crew.members) == ["web:alpha", "web:gamma"]

    await _choose(page, "alpha", "Take out of crew", keyboard=keyboard)
    await expect(_row(page, "alpha")).not_to_have_class(re.compile("member"))
    [crew] = await _squads(app).all()
    assert list(crew.members) == ["web:gamma"]

    await _choose(page, "alpha", "Join a new squad led by Main", keyboard=keyboard)
    await expect(page.locator("#buflist li.squad")).to_have_count(2)
    squads = {s.leader: list(s.members) for s in await _squads(app).all()}
    assert squads == {"web:beta": ["web:gamma"], "web:main": ["web:alpha"]}


async def test_a_squad_change_from_another_client_shows_without_a_reload(
    live: tuple[App, str], browser: Browser
) -> None:
    app, base_url = live
    await _seed(app, "web:alpha", "web:beta", "web:gamma")
    await _crew(app)
    watcher = await signed_in(browser, base_url)
    await expect(watcher.locator("#conn-label")).to_have_text("Connected")
    await watcher.evaluate("() => { window.loadedOnce = true; }")

    sender = await signed_in(browser, base_url)
    await sender.locator("#input").fill("/squad add crew gamma")
    await sender.locator("#sendbtn").click()

    gamma = watcher.locator("#buflist li.member", has_text="gamma")
    await expect(gamma).to_have_count(1)
    assert await watcher.evaluate("() => window.loadedOnce === true")
    [crew] = await _squads(app).all()
    assert list(crew.members) == ["web:alpha", "web:gamma"]


async def test_session_new_and_delete_show_without_a_reload(
    live: tuple[App, str], browser: Browser
) -> None:
    _, base_url = live
    watcher = await signed_in(browser, base_url)
    await expect(watcher.locator("#conn-label")).to_have_text("Connected")
    await watcher.locator("#newbuf").click()  # unsent: the server has no row for it
    sender = await signed_in(browser, base_url)

    async def send(command: str) -> None:
        await sender.locator("#input").fill(command)
        await sender.locator("#sendbtn").click()

    await send("/session new job")
    job = watcher.locator('#buflist li[data-thread="web:job"]')
    await expect(job).to_have_count(1)
    await expect(watcher.locator("#title")).to_have_text("New chat")

    await job.locator(".open").click()
    await expect(watcher.locator("#title")).to_have_text("job")
    await send("/session delete job")
    await expect(job).to_have_count(0)
    await expect(watcher.locator("#title")).to_have_text("Main")


async def test_a_squad_page_stays_when_the_chat_behind_it_is_deleted(
    live: tuple[App, str], browser: Browser
) -> None:
    app, base_url = live
    await _seed(app, "web:alpha", "web:beta", "web:gamma")
    await _crew(app)
    page = await signed_in(browser, base_url)
    await expect(page.locator("#conn-label")).to_have_text("Connected")
    await _row(page, "gamma").locator(".open").click()
    await _squad(page, "crew").locator(".squad-name").click()

    await app.cleanup._manager.delete("web:gamma")
    await expect(page.locator('#buflist li[data-thread="web:gamma"]')).to_have_count(0)
    await expect(page.locator("#title")).to_have_text("Squad crew")
    await expect(page.locator("#squadpage")).to_be_visible()


@pytest.mark.parametrize("width", [1280, 390])
async def test_the_row_menu_stays_inside_the_window_on_a_low_row(
    live: tuple[App, str], browser: Browser, width: int
) -> None:
    app, base_url = live
    await _seed(app, *(f"web:chat{n}" for n in range(12)))
    page = await signed_in(browser, base_url, width=width, height=500)
    if width < 760:
        await page.locator("#menu").click()
        await expect(page.locator("#buffers")).to_be_visible()

    await page.locator("#buflist li").last.locator(".more").click()
    menu = page.locator("#rowmenu")
    await expect(menu).to_be_visible()
    box = await menu.bounding_box()
    view = page.viewport_size
    assert box
    assert view
    assert box["x"] >= 0
    assert box["y"] >= 0
    assert box["x"] + box["width"] <= view["width"]
    assert box["y"] + box["height"] <= view["height"]


async def test_the_main_chat_cannot_be_a_member_and_the_refusal_is_shown(
    live: tuple[App, str], browser: Browser
) -> None:
    app, base_url = live
    await _seed(app, "web:alpha")
    page = await signed_in(browser, base_url)
    await drag_onto(page, _row(page, "Main"), _row(page, "alpha"))

    toast = page.locator("#toast")
    await expect(toast).to_be_visible()
    await expect(toast).to_have_class("bad")
    await expect(toast).to_contain_text("can't be a member")
    assert await _squads(app).all() == []


async def test_at_phone_width_a_refusal_shows_above_the_drawer(
    live: tuple[App, str], browser: Browser
) -> None:
    app, base_url = live
    await _seed(app, "web:alpha")
    page = await signed_in(browser, base_url, width=390)
    await page.locator("#menu").click()
    await expect(page.locator("#buffers")).to_be_visible()

    menu = await _open_menu(page, "Main")
    await menu.get_by_role("button", name="Join a new squad led by alpha").click()

    toast = page.locator("#toast")
    await expect(toast).to_be_visible()
    await expect(page.locator("#buffers")).not_to_be_visible()  # drawer has slid away
    box = await toast.bounding_box()
    assert box
    x, y = box["x"] + box["width"] / 2, box["y"] + box["height"] / 2
    on_top = await page.evaluate(
        "([x, y]) => !!document.elementFromPoint(x, y)?.closest('#toast')", [x, y]
    )
    assert on_top


async def test_a_chats_settings_choose_who_the_owner_hears_it_from(
    live: tuple[App, str], browser: Browser
) -> None:
    app, base_url = live
    await _seed(app, "web:main", "web:alpha", "web:beta")
    page = await signed_in(browser, base_url)
    await _row(page, "beta").locator(".open").click()
    await page.locator("#policy-btn").click()
    await page.locator("#cp-see summary").click()
    through = page.locator("#cp-main").get_by_label("Reach me through")
    await expect(through).to_have_value("")
    async with page.expect_response(lambda r: r.request.method == "POST"):
        await through.select_option(label="Main")
    await expect(through).to_have_value("web:main")
    assert await _squads(app).proxies() == {"web:beta": "web:main"}
    await page.keyboard.press("Escape")

    # Joining a squad takes the proxy away, and the page says so.
    await drag_onto(page, _row(page, "beta"), _row(page, "alpha"))
    await expect(page.locator("#toast")).to_contain_text("no longer has a proxy")
    await page.locator("#policy-btn").click()
    await expect(page.locator("#pol-deltas")).to_be_visible()
    await expect(through).not_to_be_visible()


async def test_a_proxy_chosen_while_another_is_saving_is_kept(
    live: tuple[App, str], browser: Browser
) -> None:
    """A chat's settings save each choice at once; an earlier save's end shows nothing
    of its own, and a refused one goes back to what the server holds."""
    app, base_url = live
    await _seed(app, "web:main", "web:alpha", "web:beta")
    page = await signed_in(browser, base_url)
    saves = {to: asyncio.Event() for to in ("web:main", "web:alpha")}

    async def hold(route: Route) -> None:
        if route.request.method != "POST":
            return await route.continue_()
        chosen = json.loads(route.request.post_data or "{}")["proxy"]
        if (save := saves.get(chosen)) is None:
            return await route.fulfill(status=409, body="not now")
        await save.wait()
        await route.continue_()

    await page.route(lambda url: "/proxy" in url, hold)
    await _row(page, "beta").locator(".open").click()
    await page.locator("#policy-btn").click()
    await page.locator("#cp-see summary").click()
    through = page.locator("#proxy")
    await through.select_option("web:main")
    await through.select_option("web:alpha")
    async with page.expect_response(lambda r: r.request.method == "POST"):
        saves["web:main"].set()
    # A round trip of the page's own, so what the first save started has ended.
    await page.evaluate("() => getJSON('/proxy?thread=web:beta')")
    await expect(through).to_have_value("web:alpha")
    async with page.expect_response(lambda r: "/proxy?" in r.url):
        saves["web:alpha"].set()
    await expect(through).to_have_value("web:alpha")
    assert await _squads(app).proxies() == {"web:beta": "web:alpha"}

    await through.select_option("")
    await expect(page.locator("#toast")).to_contain_text("Settings not saved: not now")
    await expect(through).to_have_value("web:alpha")


async def test_a_chats_settings_show_the_servers_proxy_when_an_older_save_ends_last(
    live: tuple[App, str], browser: Browser
) -> None:
    app, base_url = live
    await _seed(app, "web:main", "web:alpha", "web:beta")
    page = await signed_in(browser, base_url)
    older = asyncio.Event()

    async def hold_older(route: Route) -> None:
        if json.loads(route.request.post_data or "{}").get("proxy") == "web:main":
            await older.wait()
        await route.continue_()

    await page.route(lambda url: "/proxy" in url, hold_older)
    await _row(page, "beta").locator(".open").click()
    await page.locator("#policy-btn").click()
    await page.locator("#cp-see summary").click()
    through = page.locator("#proxy")
    await through.select_option("web:main")
    async with page.expect_response(lambda r: r.request.method == "POST"):
        await through.select_option("web:alpha")
    # A round trip of the page's own, so what the newer save started has ended.
    await page.evaluate("() => getJSON('/proxy?thread=web:beta')")
    await expect(through).to_have_value("web:alpha")
    async with page.expect_response(lambda r: r.request.method == "POST"):
        older.set()
    assert await _squads(app).proxies() == {"web:beta": "web:main"}
    await expect(through).to_have_value("web:main")


async def test_a_stored_proxy_that_is_no_longer_a_choice_is_not_shown_as_none(
    live: tuple[App, str], browser: Browser
) -> None:
    app, base_url = live
    await _seed(app, "web:main", "web:beta")
    # As after the owner's iMessage handle has changed.
    await app.store.ensure_session("imessage:+15550001111", "imessage")
    await _squads(app).set_proxy("web:beta", "imessage:+15550001111")
    page = await signed_in(browser, base_url)
    await _row(page, "beta").locator(".open").click()
    await page.locator("#policy-btn").click()
    await page.locator("#cp-see summary").click()
    through = page.locator("#proxy")
    await expect(through).to_be_visible()
    await expect(through).to_have_js_property("selectedIndex", -1)
    async with page.expect_response(lambda r: r.request.method == "POST"):
        await through.select_option(label="This chat")
    await expect(through).to_have_js_property("selectedIndex", 0)
    assert await _squads(app).proxies() == {}


async def test_a_temporary_session_needs_a_job_and_then_shows_as_finished(
    live: tuple[App, str], browser: Browser
) -> None:
    app, base_url = live
    await _seed(app, "web:alpha", "web:beta")
    await _crew(app)
    provider = app.cleanup._manager._provider
    assert isinstance(provider, FakeProvider)
    provider.route("You are temporary", [tool_turn("finish", {"result": "42 files"})])
    provider.route("Your role: leader", [text_turn("noted")])
    page = await signed_in(browser, base_url)
    await expect(page.locator("#finished")).not_to_be_visible()

    await _squad(page, "crew").locator(".add").click()
    dialog = page.locator("#squad-ask")
    await dialog.get_by_label("Name").fill("job")
    await dialog.get_by_label("Temporary").check()
    await dialog.locator("#sq-ok").click()
    await expect(dialog).to_be_visible()  # no job yet
    await dialog.get_by_label("First message").fill("count the files")
    await dialog.locator("#sq-ok").click()

    finished = page.locator("#finished")
    await expect(finished.locator("summary")).to_have_text("Finished (1)")
    await expect(page.locator("#buflist li", has_text="job")).to_have_count(0)
    await finished.locator("summary").click()
    await expect(finished.locator("li")).to_contain_text("crew")
    await finished.locator("li .open").click()
    await expect(page.locator("#title")).to_have_text("job")
    await expect(page.locator("#log")).to_contain_text("count the files")
    await expect(page.locator("#finishedonly")).to_be_visible()
    await expect(page.locator("#f")).not_to_be_visible()

    # The sidebar reloads around the open chat: it stays open, and stays apart.
    await page.evaluate("() => loadSessions()")
    await expect(page.locator("#title")).to_have_text("job")
    await expect(page.locator("#buflist li", has_text="job")).to_have_count(0)
    await _row(page, "beta").locator(".open").click()
    await expect(page.locator("#f")).to_be_visible()


async def test_a_chat_open_while_it_finishes_turns_read_only_in_place(
    live: tuple[App, str], browser: Browser
) -> None:
    app, base_url = live
    await _seed(app, "web:alpha", "web:beta")
    await _crew(app)
    page = await signed_in(browser, base_url)
    await _row(page, "alpha").locator(".open").click()
    await expect(page.locator("#title")).to_have_text("alpha")

    [crew] = await _squads(app).all()
    await app.cleanup._finished.finish(crew, "web:alpha", time.time(), [], [])

    await expect(page.locator("#finishedonly")).to_be_visible()
    await expect(page.locator("#title")).to_have_text("alpha")
    await expect(page.locator("#finished summary")).to_have_text("Finished (1)")
    await expect(page.locator("#buflist li", has_text="alpha")).to_have_count(0)


async def test_a_members_post_and_task_reach_the_squad_page_as_they_happen(
    live: tuple[App, str], browser: Browser, provider: FakeProvider
) -> None:
    """The owner's post wakes only the member it names; the member's post
    and its task change show on the open page with no reload, and markup is text."""
    app, base_url = live
    await _seed(app, "web:alpha", "web:beta")
    await _crew(app)
    provider.route("Your role: leader", [text_turn("noted")] * 5)
    provider.route(
        "PING-ALPHA",
        [
            tool_turn(
                "group_chat",
                {"text": 'Done with #1 <img src=x onerror="window.pwned=1">'},
                "post-1",
            ),
            tool_turn(
                "squad_task",
                {
                    "action": "update",
                    "number": 1,
                    "status": "done",
                    "note": "shipped",
                },
                "task-1",
            ),
            text_turn("ok"),
        ],
    )
    provider.route("Write the docs", [text_turn("on it")])
    page = await signed_in(browser, base_url)
    await _open_squad(page)
    await expect(page.locator("#squadpage")).to_be_visible()

    await page.locator("#sp-newtask").click()
    dialog = page.locator("#task-dialog")
    # the leader leads the squad, so only the member is offered
    await expect(dialog.locator('input[name="assignee"]')).to_have_count(1)
    await dialog.get_by_label("Name").fill("Write the docs")
    await dialog.get_by_label("alpha").check()
    await dialog.get_by_role("button", name="Save").click()
    await expect(page.locator('#sp-columns [data-status="todo"]')).to_contain_text(
        "Write the docs"
    )

    await page.locator("#input").fill("@alpha PING-ALPHA go on #1")
    await page.locator("#sendbtn").click()
    await expect(page.locator("#sp-posts")).to_contain_text(
        '<img src=x onerror="window.pwned=1">'
    )
    await expect(
        page.locator("#sp-posts li", has_text="PING-ALPHA").locator(".meta")
    ).to_have_text("You, just now")
    await expect(page.locator('#sp-columns [data-status="done"]')).to_contain_text(
        "shipped"
    )
    assert await page.evaluate("window.pwned") is None
    woken = [c for c in provider.calls if "New, from the owner" in json.dumps(c)]
    assert woken
    assert not [c for c in woken if "Your role: leader" in json.dumps(c)]

    await page.locator("#sp-posts .task-ref", has_text="#1").first.click()
    await expect(dialog).to_contain_text("shipped")
    await expect(page.locator("#sp-members li", has_text="alpha")).to_contain_text(
        "Idle"
    )


async def test_a_card_waiting_on_the_owner_marks_its_chat_until_answered(
    live: tuple[App, str], browser: Browser, provider: FakeProvider
) -> None:
    app, base_url = live
    await _seed(app, "web:alpha", "web:beta")
    await _crew(app)
    provider.route(
        "LEAD-WRITE",
        [
            tool_turn("write_file", {"path": "probe.txt", "content": "hi"}),
            text_turn("asked"),
            text_turn("left it"),  # the refusal runs a turn of its own
        ],
    )
    page = await signed_in(browser, base_url)
    await _row(page, "beta").locator(".open").click()
    await page.fill("#input", "LEAD-WRITE")
    await page.press("#input", "Enter")

    icon = _row(page, "beta").locator(".icon")
    await expect(icon).to_have_attribute("data-status", "needs_you")
    await (
        page.locator(".approval").get_by_role("button", name="Don\u2019t allow").click()
    )
    await expect(page.locator("#log")).to_contain_text("left it")
    await expect(icon).to_have_attribute("data-status", "idle")


async def test_the_page_stops_and_resumes_its_squad(
    live: tuple[App, str], browser: Browser
) -> None:
    app, base_url = live
    await _seed(app, "web:alpha", "web:beta")
    await _crew(app)
    page = await signed_in(browser, base_url)
    await _squad(page, "crew").locator(".squad-name").click()

    stop = page.locator("#sp-stop")
    await stop.click()
    await expect(stop).to_have_text("Resume")
    await expect(page.locator("#model")).to_contain_text("Stopped")
    await expect(_squad(page, "crew").locator(".squad-stopped")).to_be_visible()

    await stop.click()
    await expect(stop).to_have_text("Stop")
    await expect(_squad(page, "crew").locator(".squad-stopped")).to_be_hidden()


async def test_the_owner_sets_a_squads_spending_limit_on_its_page(
    live: tuple[App, str], browser: Browser
) -> None:
    app, base_url = live
    await _seed(app, "web:alpha", "web:beta")
    await _crew(app)
    page = await signed_in(browser, base_url)
    await _open_squad(page)
    await _tab(page, "Settings")

    await page.get_by_label("Spending limit in dollars").fill("12.5")
    async with page.expect_response(lambda r: r.request.method == "POST"):
        await page.locator("#sp-limit-form button").click()
    await expect(page.locator("#model")).to_contain_text("$12.50 limit")
    [crew] = await _squads(app).all()
    assert crew.limit_usd == 12.5


async def test_the_members_talk_switch_saves_and_takes_the_group_chat_with_it(
    live: tuple[App, str], browser: Browser
) -> None:
    app, base_url = live
    await _seed(app, "web:alpha", "web:beta")
    await _crew(app)
    page = await signed_in(browser, base_url)
    await _open_squad(page)
    group, box = page.locator("#squadpage"), page.locator("#input")
    switch = page.get_by_role("checkbox", name="Members can talk to each other")
    await _tab(page, "Settings")
    await expect(switch).to_be_checked()
    await expect(group).to_be_visible()
    await box.fill("for the group")

    await switch.click()
    await expect(group).to_be_hidden()
    await expect(switch).not_to_be_checked()
    await expect(box).to_have_attribute("aria-label", "Message beta, who leads crew")
    await expect(box).to_have_value("")  # the group's words stay with the group
    await expect(page.locator("#title")).to_have_text("Squad crew")
    [crew] = await _squads(app).all()
    assert crew.members_isolated

    # A fresh page opens on the leader's chat.
    await page.reload()
    await _open_squad(page)
    await expect(group).to_be_hidden()
    await expect(page.locator("#log .empty")).to_be_visible()
    await _tab(page, "Settings")

    await switch.click()
    await expect(group).to_be_visible()
    await expect(box).to_have_attribute("aria-label", "Message squad crew")
    [crew] = await _squads(app).all()
    assert not crew.members_isolated

    # A refused save flips the switch back.
    await page.route(
        "**/squads/members-talk", lambda r: r.fulfill(status=409, body="not now")
    )
    await switch.click()
    await expect(page.locator("#toast")).to_contain_text("not now")
    await expect(switch).to_be_checked()


async def test_the_owner_ticks_a_squads_permission_groups_and_they_stay_ticked(
    live: tuple[App, str], browser: Browser
) -> None:
    app, base_url = live
    await _seed(app, "web:alpha", "web:beta")
    await _crew(app)
    page = await signed_in(browser, base_url)
    await _open_squad(page)
    await _tab(page, "Settings")
    basic = page.get_by_role("checkbox", name="basic", exact=True)
    await expect(basic).not_to_be_checked()

    await basic.check()
    async with page.expect_response(lambda r: r.request.method == "POST"):
        await page.locator("#sp-groups-form button").click()
    await expect(basic).to_be_checked()
    [crew] = await _squads(app).all()
    assert crew.permission_groups == ("basic",)

    # Saving again unchanged leaves it ticked, and it is still what is stored.
    async with page.expect_response(lambda r: r.request.method == "POST"):
        await page.locator("#sp-groups-form button").click()
    await expect(basic).to_be_checked()
    [crew] = await _squads(app).all()
    assert crew.permission_groups == ("basic",)


async def test_on_a_phone_the_squad_page_fits_and_takes_a_task_by_keyboard(
    live: tuple[App, str], browser: Browser
) -> None:
    app, base_url = live
    await _seed(app, "web:alpha", "web:beta")
    await _crew(app)
    page = await signed_in(browser, base_url, width=390, height=700)
    await page.locator("#menu").click()
    await expect(page.locator("#buffers")).to_be_visible()
    await _squad(page, "crew").locator(".squad-name").focus()
    await page.keyboard.press("Enter")
    await expect(page.locator("#squadpage")).to_be_visible()
    icon = page.locator("#policy-btn")
    await icon.focus()
    await page.keyboard.press("Enter")
    await expect(page.locator("#cp-title")).to_be_focused()
    await expect(page.locator("#squadpage")).to_have_attribute("inert", "")
    await expect(page.locator("#sp-newtask")).to_be_enabled()
    await expect(page.locator("#sp-columns")).to_be_empty()
    assert await page.evaluate("document.documentElement.scrollWidth <= innerWidth")

    await page.locator("#sp-newtask").focus()
    await page.keyboard.press("Enter")
    dialog = page.locator("#task-dialog")
    await expect(dialog).to_be_visible()
    await expect(dialog.get_by_label("Name")).to_be_focused()
    await page.keyboard.type("Keyboard task")
    await page.keyboard.press("Enter")
    await expect(dialog).to_be_hidden()
    await expect(page.locator('#sp-columns [data-status="todo"]')).to_contain_text(
        "Keyboard task"
    )

    await page.locator("#sp-newtask").focus()
    await page.keyboard.press("Enter")
    await expect(dialog).to_be_visible()
    await page.keyboard.press("Escape")
    await expect(dialog).to_be_hidden()
    assert await page.evaluate("document.documentElement.scrollWidth <= innerWidth")

    await page.keyboard.press("Escape")
    await expect(page.locator("#chat-panel")).to_be_hidden()
    await expect(icon).to_be_focused()
    await expect(page.locator("#squadpage")).not_to_have_attribute("inert", "")


async def test_a_send_reaches_the_open_direct_tab_with_every_recipient(
    live: tuple[App, str], browser: Browser, provider: FakeProvider
) -> None:
    """A member's send shows on the open Direct messages tab, which stays open."""
    app, base_url = live
    await _seed(app, "web:alpha", "web:beta", "web:gamma", "web:delta")
    await _crew(app)
    [crew] = await _squads(app).all()
    await _squads(app).add_member(crew.id, "web:gamma", made=False)
    await _squads(app).add_member(crew.id, "web:delta", made=False)
    provider.route("Your role: leader", [text_turn("noted")] * 5)
    provider.route(
        "PING-DM",
        [
            tool_turn(
                "send_msg",
                {
                    "to": "web:beta",
                    "cc": ["web:gamma"],
                    "bcc": ["web:delta"],
                    "text": "ship it",
                },
                "dm-1",
            ),
            text_turn("ok"),
        ],
    )
    page = await signed_in(browser, base_url)
    await _open_squad(page)
    await _tab(page, "Direct messages")
    await expect(page.locator("#sp-direct-empty")).to_have_text(
        "No direct messages yet."
    )
    # The owner's post goes in with the Direct messages tab open, as the form does;
    # nothing re-reads the page, so the send lands on the open tab by itself.
    await page.evaluate(
        "() => postJSON('/squads/post', {squad: 'crew', text: '@alpha PING-DM'})"
    )
    await expect(page.locator("#sp-direct li")).to_have_count(1)
    entry = page.locator("#sp-direct li")
    await expect(entry.locator(".meta")).to_contain_text("alpha, just now")
    await expect(entry.locator(".meta")).to_contain_text("to beta")
    await expect(entry.locator(".meta")).to_contain_text("cc gamma")
    await expect(entry.locator(".meta")).to_contain_text("bcc delta")
    await expect(entry).to_contain_text("ship it")
    await expect(page.locator("#sp-direct-empty")).to_be_hidden()
    await expect(page.locator("#sp-tab-direct")).to_have_attribute(
        "aria-selected", "true"
    )


async def test_the_page_lists_a_squads_finished_sessions_to_read(
    live: tuple[App, str], browser: Browser
) -> None:
    app, base_url = live
    await _seed(app, "web:alpha", "web:beta", "web:gamma")
    await _crew(app)
    [crew] = await _squads(app).all()
    await _squads(app).add_member(crew.id, "web:gamma", made=False)
    [crew] = await _squads(app).all()
    await app.cleanup._finished.finish(crew, "web:alpha", time.time(), [], [])

    page = await signed_in(browser, base_url)
    await _open_squad(page)
    await _tab(page, "Members")
    await expect(page.locator("#sp-finished summary")).to_have_text("Finished (1)")
    await page.locator("#sp-finished summary").click()
    await page.locator("#sp-finished").get_by_role("button", name="alpha").click()
    await expect(page.locator("#finishedonly")).to_be_visible()
    await expect(page.locator("#title")).to_have_text("alpha")


async def test_a_member_reads_working_while_its_turn_runs_then_idle_with_no_reload(
    live: tuple[App, str], browser: Browser, provider: FakeProvider
) -> None:
    """A member's row reads working while its turn runs, and idle once it ends."""
    app, base_url = live
    await _seed(app, "web:alpha", "web:beta")
    await _crew(app)
    provider.route("Your role: leader", [text_turn("noted")] * 2)
    release = asyncio.Event()
    # It is reminded once that it has not answered.
    provider.route("PING-HOLD", [text_turn("ok")] * 2, hold=release)
    page = await signed_in(browser, base_url)
    await _open_squad(page)
    await expect(page.locator("#squadpage")).to_be_visible()

    await page.locator("#input").fill("@alpha PING-HOLD")
    await page.locator("#sendbtn").click()
    alpha = page.locator("#sp-members li", has_text="alpha")
    await expect(alpha).to_contain_text("Working")
    release.set()
    await expect(alpha).to_contain_text("Idle")


async def test_the_owner_sets_the_squads_repo_and_how_work_lands_on_its_page(
    live: tuple[App, str], browser: Browser, provider: FakeProvider, tmp_path: Path
) -> None:
    """The repo and the how-work-lands note save from the page and show back in it."""
    app, base_url = live
    await _seed(app, "web:alpha", "web:beta")
    await _crew(app)
    provider.route("Your role: leader", [text_turn("noted")])
    repo = make_repo(tmp_path / "repo")
    page = await signed_in(browser, base_url)
    await _open_squad(page)
    await _tab(page, "Settings")
    await page.locator("#sp-repo").fill(str(repo))
    await page.locator("#sp-landing").fill("merge into dev")
    async with page.expect_response(lambda r: r.url.endswith("/squads/repo")) as saved:
        await page.locator("#sp-repo-form button").click()
    assert (await saved.value).ok
    await expect(page.locator("#sp-repo")).to_have_value(str(repo))
    [crew] = await _squads(app).all()
    assert (crew.repo, crew.landing) == (str(repo), "merge into dev")


async def test_a_task_made_to_wait_on_another_says_so_on_its_card(
    live: tuple[App, str], browser: Browser, provider: FakeProvider
) -> None:
    """A task saved with a dependency shows which task it waits on."""
    app, base_url = live
    await _seed(app, "web:alpha", "web:beta")
    await _crew(app)
    provider.route("Your role: leader", [text_turn("noted")] * 2)
    page = await signed_in(browser, base_url)
    await _open_squad(page)
    await expect(page.locator("#squadpage")).to_be_visible()

    dialog = page.locator("#task-dialog")
    await page.locator("#sp-newtask").click()
    await dialog.get_by_label("Name").fill("First")
    await dialog.get_by_role("button", name="Save").click()
    await expect(page.locator('#sp-columns [data-status="todo"]')).to_contain_text(
        "First"
    )

    await page.locator("#sp-newtask").click()
    await dialog.get_by_label("Name").fill("Second")
    await dialog.get_by_label("#1 First").check()
    await dialog.get_by_role("button", name="Save").click()
    await expect(page.locator('#sp-columns [data-status="waiting"]')).to_contain_text(
        "Second"
    )
    await expect(page.locator("#sp-columns")).to_contain_text("Waits on #1")


async def test_the_owner_adds_a_note_on_the_page(
    live: tuple[App, str], browser: Browser, provider: FakeProvider
) -> None:
    """A note is kept beside a done task's result, wakes nobody, and is all that is
    sent; finishing the task again does not send the old result back."""
    app, base_url = live
    await _seed(app, "web:alpha", "web:beta")
    await _crew(app)
    [crew] = await _squads(app).all()
    done = SquadTask(
        1,
        "Write the docs",
        status="done",
        result="shipped",
        notes=(TaskNote("web:alpha", time.time(), "shipped"),),
    )
    await _squads(app).tasks.save(crew.id, [done])
    provider.route("Your role: leader", [text_turn("noted")] * 2)
    page = await signed_in(browser, base_url)
    await _open_squad(page)
    card = page.locator("#sp-columns .task")
    dialog = page.locator("#task-dialog")
    note, notes = dialog.get_by_label("Note"), dialog.locator("#task-notes li")

    await page.locator("#sp-columns summary").click()  # Done folds shut at first
    await card.get_by_role("button").click()
    await expect(dialog.locator("#task-result")).to_have_text("shipped")
    await expect(notes).to_have_text(["member alpha, just nowshipped"])
    await dialog.get_by_role("button", name="Edit").click()
    await expect(note).to_have_value("")
    await expect(note).to_have_accessible_description(
        "A note on its own wakes nobody. To redirect work, write to the leader."
    )
    await note.fill("Tell sales <b>too</b>")
    async with (
        page.expect_request("**/squads/tasks") as sent,
        page.expect_response("**/squads/tasks"),
    ):
        await dialog.get_by_role("button", name="Save").click()
    assert (await sent.value).post_data_json == {
        "squad": "crew",
        "number": 1,
        "note": "Tell sales <b>too</b>",
    }
    await expect(dialog).to_be_hidden()
    assert provider.calls == []

    await page.evaluate("() => refreshPage()")
    # The card already says "shipped", so wait for the read that holds the note.
    await page.wait_for_function("() => pageView.tasks[0].notes.length === 2")
    await card.get_by_role("button").click()
    await expect(notes).to_have_text(
        ["member alpha, just nowshipped", "the owner, just nowTell sales <b>too</b>"]
    )
    await expect(dialog.locator("#task-result")).to_have_text("shipped")

    await dialog.get_by_role("button", name="Edit").click()
    await dialog.get_by_label("Status").select_option("in_progress")
    await dialog.get_by_role("button", name="Save").click()
    await expect(page.locator('[data-status="in_progress"] .task')).to_have_count(1)
    await card.get_by_role("button").click()
    await dialog.get_by_role("button", name="Edit").click()
    await expect(note).to_have_value("")
    await dialog.get_by_label("Status").select_option("done")
    async with (
        page.expect_request("**/squads/tasks") as sent,
        page.expect_response("**/squads/tasks"),
    ):
        await dialog.get_by_role("button", name="Save").click()
    assert (await sent.value).post_data_json == {
        "squad": "crew",
        "number": 1,
        "status": "done",
    }


async def test_the_page_shows_the_leaders_proxy_and_retries_a_failed_read(
    live: tuple[App, str], browser: Browser, provider: FakeProvider
) -> None:
    """The leader's proxy select shows the proxy the server holds, however it changed;
    a read that failed is made again on the page's next read, and Save keeps it."""
    app, base_url = live
    await _seed(app, "web:main", "web:alpha", "web:beta")
    await _crew(app)
    provider.route("Your role: leader", [text_turn("noted")] * 3)
    failed = False

    async def fail_first_read(route: Route) -> None:
        nonlocal failed
        if failed:
            await route.continue_()
        else:
            failed = True
            await route.abort()

    page = await signed_in(browser, base_url)
    await page.route(lambda url: "/proxy?" in url, fail_first_read)
    await _open_squad(page)
    await _tab(page, "Settings")
    await expect(page.locator("#squadpage")).to_be_visible()

    await page.locator("#sp-limit").fill("5")
    async with page.expect_response(lambda r: r.url.endswith("/squads/limit")):
        await page.locator("#sp-limit-form button").click()
    await expect(page.locator("#sp-proxy-form")).to_be_visible()
    proxy = page.locator("#sp-proxy")
    await expect(proxy).to_have_value("")

    response = await page.request.post(
        f"{base_url}/proxy", data={"thread": "web:beta", "proxy": "web:main"}
    )
    assert response.ok
    await expect(proxy).to_have_value("web:main")

    async with page.expect_response(
        lambda r: r.url.endswith("/proxy") and r.request.method == "POST"
    ):
        await page.locator("#sp-proxy-form button").click()
    await expect(proxy).to_have_value("web:main")
    assert await _squads(app).proxies() == {"web:beta": "web:main"}


async def _open_docs_after_crew(
    live: tuple[App, str],
    browser: Browser,
    docs_read: Callable[[Route], Awaitable[None]],
) -> Page:
    """Open the page of crew, which has every setting, a task and a post, then that of
    docs, which has only a repo; `docs_read` handles each read of docs."""
    app, base_url = live
    await _seed(app, "web:alpha", "web:beta", "web:gamma")
    await _crew(app)
    crew = (await _squads(app).all())[0]
    await _squads(app).set_repo(crew.id, "/repos/crew", "merge into dev")
    await _squads(app).set_limit(crew.id, 12.5)
    docs = await _squads(app).insert("docs", "web:gamma", made=False)
    await _squads(app).set_repo(docs.id, "/repos/docs", None)
    page = await signed_in(browser, base_url)
    for path, change in (("tasks", {"name": "Ship it"}), ("post", {"text": "Go"})):
        reply = await page.request.post(
            f"{base_url}/squads/{path}", data={"squad": "crew", **change}
        )
        assert reply.ok
    await page.route(lambda url: "/squads/page?squad=docs" in url, docs_read)

    await _open_squad(page)
    await _tab(page, "Settings")
    await expect(page.locator("#sp-repo")).to_have_value("/repos/crew")
    await expect(page.locator("#sp-landing")).to_have_value("merge into dev")
    await expect(page.locator("#sp-limit")).to_have_value("12.5")
    await expect(page.locator("#sp-columns")).to_contain_text("Ship it")
    await expect(page.locator("#sp-posts li")).to_have_count(1)
    await expect(page.locator("#sp-proxy-form")).to_be_visible()

    await _open_squad(page, "docs")
    await expect(page.locator("#title")).to_have_text("Squad docs")
    return page


# The squad panel's controls, but not its tabs, which only change what is shown.
PAGE_CONTROLS = "#cp-squad :is(button, input, textarea, select):not([role=tab])"


async def _expect_blank_page(page: Page) -> None:
    """The page shows nothing of any squad, and nothing on it can be changed."""
    await expect(page.locator("#sp-stop")).to_be_disabled()
    for field in ("#input", "#sp-repo", "#sp-landing", "#sp-limit"):
        await expect(page.locator(field)).to_have_value("")
    for section in ("#sp-members", "#sp-columns", "#sp-posts", "#sp-direct"):
        await expect(page.locator(section)).to_be_empty()
    for part in ("#sp-finished", "#sp-older", "#sp-direct-older", "#sp-proxy-form"):
        await expect(page.locator(part)).to_be_hidden()
    await expect(
        page.locator(f"{PAGE_CONTROLS}:enabled:not(#sp-direct-older)")
    ).to_have_count(0)


async def _expect_docs_page(page: Page) -> None:
    """The page shows docs's own settings, and its controls work."""
    await expect(page.locator("#sp-repo")).to_have_value("/repos/docs")
    await expect(page.locator("#sp-landing")).to_have_value("")
    await expect(page.locator("#sp-members")).to_contain_text("gamma")
    await expect(page.locator("#sp-columns")).to_be_empty()
    await expect(page.locator(f"{PAGE_CONTROLS}:disabled")).to_have_count(0)


async def test_a_squads_page_is_blank_and_locked_until_that_squad_is_read(
    live: tuple[App, str], browser: Browser, provider: FakeProvider
) -> None:
    """The last squad's settings never show while the next squad's read runs."""
    provider.route("Your role: leader", [text_turn("noted")] * 3)
    read = asyncio.Event()

    async def hold_read(route: Route) -> None:
        await read.wait()
        await route.continue_()

    page = await _open_docs_after_crew(live, browser, hold_read)
    await _expect_blank_page(page)

    read.set()
    await _expect_docs_page(page)


async def test_a_squads_page_stays_blank_and_locked_when_its_read_fails(
    live: tuple[App, str], browser: Browser, provider: FakeProvider
) -> None:
    """A failed read says so and unlocks nothing; the next read that works does."""
    app, base_url = live
    provider.route("Your role: leader", [text_turn("noted")] * 3)
    failing = True

    async def fail_read(route: Route) -> None:
        await (route.abort() if failing else route.continue_())

    page = await _open_docs_after_crew(live, browser, fail_read)
    await expect(page.locator("#toast")).to_contain_text("load this squad")
    await _expect_blank_page(page)

    failing = False
    reply = await page.request.post(
        f"{base_url}/squads/limit", data={"squad": "docs", "limit": "7"}
    )
    assert reply.ok
    await _expect_docs_page(page)
    await expect(page.locator("#sp-limit")).to_have_value("7")


async def _hold_posts(page: Page, path: str) -> tuple[asyncio.Event, asyncio.Event]:
    """Hold the page's posts to ``path``. The first event is set once one is held,
    and setting the second lets them go."""
    held, release = asyncio.Event(), asyncio.Event()

    async def hold(route: Route) -> None:
        if route.request.method == "POST" and not release.is_set():
            held.set()
            await release.wait()
        await route.continue_()

    await page.route(lambda url: url.endswith(path), hold)
    return held, release


async def test_a_proxy_saved_late_leaves_the_next_squads_page_alone(
    live: tuple[App, str], browser: Browser, provider: FakeProvider
) -> None:
    """A squad's save that ends once another's page is open never fills that page."""
    app, base_url = live
    await _seed(app, "web:main", "web:alpha", "web:beta", "web:gamma")
    await _crew(app)
    await _squads(app).insert("docs", "web:gamma", made=False)
    provider.route("Your role: leader", [text_turn("noted")] * 3)
    page = await signed_in(browser, base_url)
    saving, save = await _hold_posts(page, "/proxy")
    proxy, submit = page.locator("#sp-proxy"), page.locator("#sp-proxy-form button")
    await _open_squad(page)
    await _tab(page, "Settings")
    await proxy.select_option("web:main")
    await submit.click()
    await asyncio.wait_for(saving.wait(), 5)

    await _open_squad(page, "docs")
    await expect(page.locator("#sp-members")).to_contain_text("gamma")
    await expect(proxy).to_be_visible()
    await expect(proxy).to_have_value("")
    async with page.expect_response(lambda r: r.url.endswith("/proxy")):
        save.set()
    # A round trip of the page's own, so what the late save started has ended.
    await page.locator("#sp-limit").fill("5")
    async with page.expect_response(lambda r: r.url.endswith("/squads/limit")):
        await page.locator("#sp-limit-form button").click()

    async with page.expect_response(lambda r: r.url.endswith("/proxy")):
        await submit.click()
    assert await _squads(app).proxies() == {"web:beta": "web:main"}
    await expect(proxy).to_have_value("")


async def test_a_proxy_picked_on_the_page_is_kept_until_the_squads_leader_changes(
    live: tuple[App, str], browser: Browser, provider: FakeProvider
) -> None:
    app, base_url = live
    await _seed(app, "web:main", "web:alpha", "web:beta", "web:gamma")
    await _crew(app)
    provider.route("Your role: leader", [text_turn("noted")] * 3)
    page = await signed_in(browser, base_url)
    saving, save = await _hold_posts(page, "/proxy")
    proxy = page.locator("#sp-proxy")
    await _open_squad(page)
    await _tab(page, "Settings")
    await proxy.select_option("web:main")
    await page.locator("#sp-proxy-form button").click()
    await asyncio.wait_for(saving.wait(), 5)

    await proxy.select_option("web:gamma")
    async with page.expect_response(lambda r: "/proxy?" in r.url):
        save.set()
    await page.evaluate("() => getJSON('/proxy?thread=web:beta')")
    await expect(proxy).to_be_visible()
    await expect(proxy).to_have_value("web:gamma")
    assert await _squads(app).proxies() == {"web:beta": "web:main"}

    reply = await page.request.post(
        f"{base_url}/squads/leader", data={"squad": "crew", "session": "alpha"}
    )
    assert reply.ok
    await expect(page.locator("#model")).to_contain_text("Led by alpha")
    await expect(proxy).to_be_visible()
    await expect(proxy).to_have_value("")


@pytest.mark.parametrize("reopened", ["crew", "docs"])
async def test_a_task_saved_late_leaves_the_dialog_opened_since_alone(
    live: tuple[App, str], browser: Browser, provider: FakeProvider, reopened: str
) -> None:
    """A save that ends once a page was opened again never closes that page's form."""
    app, base_url = live
    await _seed(app, "web:alpha", "web:beta", "web:gamma")
    await _crew(app)
    await _squads(app).insert("docs", "web:gamma", made=False)
    provider.route("Your role: leader", [text_turn("noted")] * 3)
    page = await signed_in(browser, base_url)
    saving, save = await _hold_posts(page, "/squads/tasks")
    dialog = page.locator("#task-dialog")
    name = dialog.get_by_label("Name")
    await _open_squad(page)
    await page.locator("#sp-newtask").click()
    await name.fill("Slow")
    await dialog.get_by_role("button", name="Save").click()
    await asyncio.wait_for(saving.wait(), 5)
    await page.keyboard.press("Escape")

    await _row(page, "alpha").locator(".open").click()
    await _open_squad(page, reopened)
    await page.locator("#sp-newtask").click()
    await name.fill("Draft")
    async with page.expect_response(lambda r: r.url.endswith("/squads/tasks")):
        save.set()
    # A round trip of the page's own, so what the late save started has ended.
    await page.evaluate("() => loadSessions()")

    await expect(dialog).to_be_visible()
    await expect(name).to_have_value("Draft")
    [crew, _] = await _squads(app).all()
    assert [task.name for task in await _squads(app).tasks.all(crew.id)] == ["Slow"]


async def test_the_row_menu_guards_and_unguards_a_chat(
    live: tuple[App, str], browser: Browser
) -> None:
    app, base_url = live
    await _seed(app, "web:alpha")
    page = await signed_in(browser, base_url)
    shielded = re.compile(r"\bshielded\b")
    alpha = _row(page, "alpha")
    await expect(_row(page, "Main")).to_have_class(shielded)  # from the start
    await expect(alpha).not_to_have_class(shielded)

    menu = await _open_menu(page, "alpha")
    await menu.get_by_role("button", name="Guard").click()
    await expect(alpha).to_have_class(shielded)
    await expect(alpha.locator(".open > .sr")).to_contain_text("Guarded")
    assert await app.store.shielded("web:alpha")
    await page.reload()
    await expect(alpha).to_have_class(shielded)

    menu = await _open_menu(page, "alpha")
    await menu.get_by_role("button", name="Unguard").click()
    await expect(alpha).not_to_have_class(shielded)
    assert not await app.store.shielded("web:alpha")


async def test_a_finished_chat_can_be_guarded_and_unguarded_from_its_menu(
    live: tuple[App, str], browser: Browser
) -> None:
    app, base_url = live
    await _seed(app, "web:alpha", "web:beta")
    await _crew(app)
    [crew] = await _squads(app).all()
    await app.cleanup._finished.finish(crew, "web:alpha", time.time(), [], [])
    page = await signed_in(browser, base_url)
    finished = page.locator("#finished")
    await finished.locator("summary").click()
    shielded = re.compile(r"\bshielded\b")
    done = finished.locator("li", has_text="alpha")

    await done.locator(".more").click()
    await page.locator("#rowmenu").get_by_role("button", name="Guard").click()
    await expect(done).to_have_class(shielded)
    assert await app.store.shielded("web:alpha")

    await done.locator(".more").click()
    await page.locator("#rowmenu").get_by_role("button", name="Unguard").click()
    await expect(done).not_to_have_class(shielded)
    assert not await app.store.shielded("web:alpha")


async def test_a_squad_delete_leaves_a_guarded_chat_on_screen(
    live: tuple[App, str], browser: Browser
) -> None:
    app, base_url = live
    await _seed(app, "web:alpha", "web:beta")
    await _crew(app, made=True, member=("web:alpha", True))
    await app.store.set_shielded("web:alpha", True)
    page = await signed_in(browser, base_url)
    await _row(page, "alpha").locator(".open").click()
    await expect(page.locator("#title")).to_have_text("alpha")
    await _squad(page, "crew").locator(".kill").click()
    dialog = page.locator("#squad-ask")
    await dialog.get_by_label("Delete the chats made for this squad").check()
    await dialog.locator("#sq-ok").click()

    await expect(page.locator("#toast")).to_contain_text("skipped 1 guarded: alpha")
    await expect(_row(page, "beta")).to_have_count(0)
    await expect(page.locator("#title")).to_have_text("alpha")


async def test_a_squad_delete_that_keeps_a_busy_chat_drops_the_deleted_ones(
    live: tuple[App, str], browser: Browser, monkeypatch: pytest.MonkeyPatch
) -> None:
    app, base_url = live
    await _seed(app, "web:alpha", "web:beta")
    await _crew(app, made=True, member=("web:alpha", True))
    manager = app.cleanup._manager
    delete = manager.delete

    async def beta_just_got_busy(thread_key: str, **options: Any) -> bool:
        return thread_key != "web:beta" and await delete(thread_key, **options)

    monkeypatch.setattr(manager, "delete", beta_just_got_busy)
    page = await signed_in(browser, base_url)
    await _row(page, "alpha").locator(".open").click()
    await expect(page.locator("#title")).to_have_text("alpha")
    await _squad(page, "crew").locator(".kill").click()
    dialog = page.locator("#squad-ask")
    await dialog.get_by_label("Delete the chats made for this squad").check()
    await dialog.locator("#sq-ok").click()

    await expect(page.locator("#toast")).to_contain_text("still working: beta")
    await expect(_row(page, "alpha")).to_have_count(0)
    await expect(page.locator("#title")).to_have_text("Main")
    await expect(_row(page, "beta")).to_be_visible()


async def _hold_streams(page: Page) -> asyncio.Event:
    """Hold every stream the page opens from now on, until the event is set."""
    release = asyncio.Event()

    async def hold(route: Route) -> None:
        await release.wait()
        await route.continue_()

    await page.route(lambda url: "/events" in url, hold)
    return release


async def test_clicking_the_open_chat_keeps_its_stream_and_closes_a_squad_page(
    live: tuple[App, str], browser: Browser
) -> None:
    """A stream opened again would miss a slash command's reply sent meanwhile."""
    app, base_url = live
    await _seed(app, "web:alpha", "web:beta")
    await _crew(app)
    page = await signed_in(browser, base_url)
    await _row(page, "alpha").locator(".open").click()
    await expect(page.locator("#conn-label")).to_have_text("Connected")
    await wait_for(lambda: app.hub.is_watched("web:alpha"))
    release = await _hold_streams(page)
    await _squad(page, "crew").locator(".squad-name").click()
    await expect(page.locator("#squadpage")).to_be_visible()

    await _row(page, "alpha").locator(".open").click()
    await expect(page.locator("#squadpage")).to_be_hidden()
    await expect(page.locator("#title")).to_have_text("alpha")
    await page.fill("#input", "/squad list")
    await page.press("#input", "Enter")
    await expect(page.locator("#log .msg.chief")).to_contain_text("crew")
    release.set()


async def test_a_new_chat_named_by_its_first_message_shows_the_reply(
    live: tuple[App, str], browser: Browser, provider: FakeProvider
) -> None:
    _, base_url = live
    provider.route("hello there", [text_turn("hi yourself")])
    page = await signed_in(browser, base_url)
    await page.locator("#newbuf").click()
    await _row(page, "New chat").locator(".open").click()
    await page.fill("#input", "hello there")
    await page.press("#input", "Enter")
    await expect(page.locator("#title")).to_have_text("hello there")
    await expect(page.locator("#log .msg.chief")).to_have_text("Chief: hi yourself")


async def test_a_squad_change_made_while_a_chats_stream_opens_still_shows(
    live: tuple[App, str], browser: Browser
) -> None:
    """No client is listening then, so the change's one frame reaches no one."""
    app, base_url = live
    await _seed(app, "web:alpha", "web:beta")
    await _crew(app)
    page = await signed_in(browser, base_url)
    await expect(page.locator("#conn-label")).to_have_text("Connected")
    release = await _hold_streams(page)
    await _row(page, "alpha").locator(".open").click()
    await expect(page.locator("#title")).to_have_text("alpha")

    [crew] = await _squads(app).all()
    await app.cleanup._finished.finish(crew, "web:alpha", time.time(), [], [])
    release.set()
    await expect(page.locator("#finishedonly")).to_be_visible()


async def _hold_sessions(page: Page) -> tuple[asyncio.Event, asyncio.Event]:
    """Hold the answers to the page's reads of its chats. The first event is set once
    one is made, and setting the second lets them go."""
    made, release = asyncio.Event(), asyncio.Event()

    async def hold(route: Route) -> None:
        response = await route.fetch()
        made.set()
        await release.wait()
        await route.fulfill(response=response)

    await page.route(lambda url: url.endswith("/sessions"), hold)
    return made, release


async def test_the_page_loading_leaves_a_drawer_the_owner_opened(
    live: tuple[App, str], browser: Browser
) -> None:
    _, base_url = live
    page = await browser.new_page(viewport={"width": 390, "height": 500})
    _, load = await _hold_sessions(page)
    await login(page, base_url)
    await page.locator("#menu").click()
    await expect(page.locator("#buffers")).to_be_visible()
    load.set()
    await expect(page.locator("#conn-label")).to_have_text("Connected")
    await expect(page.locator("body")).to_have_class("drawer")


async def test_a_new_chat_begun_while_the_page_loads_closes_the_drawer(
    live: tuple[App, str], browser: Browser
) -> None:
    _, base_url = live
    page = await browser.new_page(viewport={"width": 390, "height": 500})
    _, load = await _hold_sessions(page)
    await login(page, base_url)
    await page.locator("#menu").click()
    await page.locator("#newbuf").click()
    await expect(page.locator("body")).not_to_have_class("drawer")
    load.set()
    await expect(page.locator("#conn-label")).to_have_text("Connected")
    await expect(page.locator("#title")).to_have_text("New chat")


async def test_a_save_on_the_squad_page_shows_the_reply(
    live: tuple[App, str], browser: Browser, provider: FakeProvider, tmp_path: Path
) -> None:
    app, base_url = live
    await _seed(app, "web:alpha", "web:beta")
    await _crew(app)
    provider.route("Your role: leader", [text_turn("noted")] * 3)
    repo = make_repo(tmp_path / "repo")
    page = await signed_in(browser, base_url)
    toast = page.locator("#toast")
    await _open_squad(page)

    await page.locator("#input").fill("Go")
    await page.locator("#sendbtn").click()
    await expect(toast).to_contain_text("posted p-")
    await expect(toast).not_to_have_class("bad")
    await _tab(page, "Settings")
    await page.locator("#sp-limit").fill("5")
    await page.locator("#sp-limit-form button").click()
    await expect(toast).to_have_text("squad crew limit set to $5.00")
    await page.locator("#sp-repo").fill(str(repo))
    await page.locator("#sp-repo-form button").click()
    await expect(toast).to_contain_text(f"squad crew works on {repo}")


async def test_a_post_saved_late_leaves_the_draft_typed_since_alone(
    live: tuple[App, str], browser: Browser, provider: FakeProvider
) -> None:
    """A save empties its form only on the page it was made on, not one opened again."""
    app, base_url = live
    await _seed(app, "web:alpha", "web:beta")
    await _crew(app)
    provider.route("Your role: leader", [text_turn("noted")] * 3)
    page = await signed_in(browser, base_url)
    saving, save = await _hold_posts(page, "/squads/post")
    draft = page.locator("#input")
    await _squad(page, "crew").locator(".squad-name").click()
    await draft.fill("Go")
    await page.locator("#sendbtn").click()
    await asyncio.wait_for(saving.wait(), 5)

    await _row(page, "alpha").locator(".open").click()
    await _squad(page, "crew").locator(".squad-name").click()
    await draft.fill("Draft")
    save.set()
    await expect(page.locator("#sp-posts")).to_contain_text("Go")
    # A round trip of the page's own, so what the late save started has ended.
    await page.evaluate("() => loadSessions()")
    await expect(draft).to_have_value("Draft")


async def test_a_post_saved_late_on_the_same_open_page_keeps_the_next_draft(
    live: tuple[App, str], browser: Browser, provider: FakeProvider
) -> None:
    """A save empties only the fields that still hold what it sent."""
    app, base_url = live
    await _seed(app, "web:alpha", "web:beta")
    await _crew(app)
    provider.route("Your role: leader", [text_turn("noted")] * 3)
    page = await signed_in(browser, base_url)
    saving, save = await _hold_posts(page, "/squads/post")
    draft = page.locator("#input")
    await _squad(page, "crew").locator(".squad-name").click()
    await draft.fill("first")
    await page.locator("#sendbtn").click()
    await asyncio.wait_for(saving.wait(), 5)

    await draft.fill("second")
    save.set()
    await expect(page.locator("#toast")).to_contain_text("posted p-")
    await expect(page.locator("#sp-posts")).to_contain_text("first")
    await expect(draft).to_have_value("second")
    await page.locator("#sendbtn").click()
    await expect(draft).to_have_value("")


async def test_a_squad_renamed_while_its_page_is_open_keeps_the_page(
    live: tuple[App, str], browser: Browser
) -> None:
    app, base_url = live
    await _seed(app, "web:alpha", "web:beta")
    await _crew(app)
    page = await signed_in(browser, base_url)
    await _open_squad(page)
    await expect(page.locator("#sp-members")).to_contain_text("alpha")
    await _tab(page, "Settings")

    reply = await page.request.post(
        f"{base_url}/send", data={"thread": "web:main", "text": "/squad rename crew hq"}
    )
    assert reply.ok
    await expect(page.locator("#title")).to_have_text("Squad hq")
    await expect(page.locator("#squadpage")).to_be_visible()
    await expect(page.locator("#toast")).to_be_hidden()
    await expect(page.locator("#sp-stop")).to_have_attribute("aria-label", "Stop hq")
    await page.locator("#sp-limit").fill("5")
    await page.locator("#sp-limit-form button").click()
    await expect(page.locator("#model")).to_contain_text("$5.00 limit")


async def test_a_reply_in_the_chat_hidden_by_a_squad_page_is_marked_unread(
    live: tuple[App, str], browser: Browser, provider: FakeProvider
) -> None:
    app, base_url = live
    await _seed(app, "web:alpha", "web:beta", "web:gamma", "web:delta")
    await _crew(app)
    page = await signed_in(browser, base_url)
    unread = re.compile("unread")

    async def reply_behind_the_page(title: str) -> Locator:
        """Have a chat in view answer once the squad's page hides it; its row."""
        release = asyncio.Event()
        provider.route(f"PING-{title}", [text_turn("ok")], hold=release)
        row = _row(page, title)
        await row.locator(".open").click()
        await page.fill("#input", f"PING-{title}")
        await page.press("#input", "Enter")
        await expect(page.locator("#working")).to_be_visible()
        await _squad(page, "crew").locator(".squad-name").click()
        await expect(row).not_to_have_class(unread)
        release.set()
        await expect(row).to_have_class(unread)
        return row

    gamma = await reply_behind_the_page("gamma")
    await _row(page, "alpha").locator(".open").click()
    await expect(page.locator("#title")).to_have_text("alpha")
    await expect(gamma).to_have_class(unread)  # not seen yet
    await gamma.locator(".open").click()
    await expect(gamma).not_to_have_class(unread)

    delta = await reply_behind_the_page("delta")
    reply = await page.request.post(f"{base_url}/squads/delete", data={"squad": "crew"})
    assert reply.ok
    await expect(page.locator("#title")).to_have_text("delta")
    await expect(delta).not_to_have_class(unread)


async def test_a_pin_made_while_the_sidebar_reloads_is_kept(
    live: tuple[App, str], browser: Browser
) -> None:
    """The reload's answer was made before the pin, so it must not undo it."""
    app, base_url = live
    await _seed(app, "web:alpha")
    page = await signed_in(browser, base_url)
    await expect(page.locator("#conn-label")).to_have_text("Connected")
    made, release = await _hold_sessions(page)
    await page.evaluate("() => { window.reloaded = loadSessions(); }")
    await asyncio.wait_for(made.wait(), 5)
    await page.get_by_role("button", name="Pin alpha", exact=True).click()
    unpin = page.get_by_role("button", name="Unpin alpha", exact=True)
    await expect(unpin).to_have_count(1)
    release.set()
    await page.evaluate("() => window.reloaded")
    await expect(unpin).to_have_count(1)


async def test_a_reply_that_arrives_while_the_sidebar_reloads_is_kept(
    live: tuple[App, str], browser: Browser, provider: FakeProvider
) -> None:
    """The reload's answer was made before the reply, so its order is the old one."""
    app, base_url = live
    await _seed(app, "web:alpha", "web:beta")
    provider.route("PING", [text_turn("the answer")])
    page = await signed_in(browser, base_url)
    await expect(page.locator("#conn-label")).to_have_text("Connected")
    first = page.locator("#buflist li").first
    await expect(first).not_to_contain_text("alpha")
    made, release = await _hold_sessions(page)
    await page.evaluate("() => { window.reloaded = loadSessions(); }")
    await asyncio.wait_for(made.wait(), 5)
    reply = await page.request.post(
        f"{base_url}/send", data={"thread": "web:alpha", "text": "PING"}
    )
    assert reply.ok
    await expect(first).to_contain_text("alpha")
    release.set()
    await page.evaluate("() => window.reloaded")
    await expect(first).to_contain_text("alpha")
    await expect(first).to_have_class(re.compile("unread"))
