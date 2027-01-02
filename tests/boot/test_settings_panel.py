"""A chat's settings panel and the rank mark in the header, in a real browser against
a live daemon; and every built-in tool has a title. The browser tests are marked
``browser`` like the other e2e tests."""

import re
import sys
import time
from collections.abc import AsyncIterator, Callable
from contextlib import AbstractAsyncContextManager, asynccontextmanager
from pathlib import Path
from typing import Any

import pytest
from playwright.async_api import Browser, Locator, Page, Route, ViewportSize, expect

from chief.boot.app import App, build_app
from chief.contacts import CONTACTS_NAME
from chief.persistence.session_dirs import session_dir
from chief.persistence.session_files import SETTINGS_FILE, SessionFiles
from chief.tools.registry import Tool, ToolRegistry
from chief.web.assets import read
from tests.boot.browser import live_config, login, serving
from tests.boot.test_e2e_squads import _squads, browser
from tests.fakes import FakeProvider, text_turn
from tests.node_js import needs_node, run_js

__all__ = ["browser"]  # fixture

pytestmark = [
    pytest.mark.browser,
    pytest.mark.timeout(120),
    pytest.mark.asyncio(loop_scope="module"),  # the loop its Chromium runs on
]

PHONE: ViewportSize = {"width": 390, "height": 844}
DESKTOP: ViewportSize = {"width": 1280, "height": 800}
ANA = "+15550001111"
CORNER = """() => {
  const r = document.getElementById('policy-btn').getBoundingClientRect();
  return [r.x, r.y];
}"""
SPILLING = """() => [...document.querySelectorAll('#topbar *, #chat-panel *')]
  .filter((e) => e.getClientRects().length
    && e.getBoundingClientRect().right > innerWidth + 1)
  .map((e) => e.id || e.className || e.tagName)"""
Open = Callable[..., AbstractAsyncContextManager[tuple[App, Page]]]
SERVICE = """
from mcp.server.fastmcp import FastMCP

mcp = FastMCP("testsrv")


@mcp.tool()
def add() -> str:
    return ""


@mcp.tool()
def list_things() -> str:
    return ""


mcp.run()
"""


@pytest.fixture
def cockpit(tmp_path: Path, sock_path: Path, browser: Browser) -> Open:
    """Opens a daemon with Main, Research, Trip and Ana's texts, showing Research."""

    @asynccontextmanager
    async def opened(
        size: ViewportSize = DESKTOP,
        provider: FakeProvider | None = None,
        settings: str = "",
        thread: str = "web:Research",
        service: bool = False,
        **overrides: Any,
    ) -> AsyncIterator[tuple[App, Page]]:
        servers = {}
        if service:
            (tmp_path / "server.py").write_text(SERVICE)
            command = [sys.executable, str(tmp_path / "server.py")]
            servers = {"testsrv": {"command": command}}
        config = live_config(tmp_path, sock_path, mcp_servers=servers, **overrides)
        (config.db_path.parent / CONTACTS_NAME).write_text(f"{ANA}: Ana Silva\n")
        async with serving(config, provider or FakeProvider([])) as (app, base):
            for web in ("web:main", "web:Trip", "web:Research"):
                await app.store.ensure_session(web, "web")
            await app.store.ensure_session(ANA, "imessage")
            if settings:
                _seed(thread, settings)
            page = await browser.new_page(viewport=size)
            await login(page, base)
            await _go(page, thread)
            yield app, page
            await page.close()

    return opened


def _seed(thread: str, text: str) -> None:
    """Write a chat's settings file in the running daemon's home (its cwd)."""
    folder = session_dir(thread)
    folder.mkdir(parents=True, exist_ok=True)
    (folder / SETTINGS_FILE).write_text(text)


async def _go(page: Page, thread: str) -> None:
    """Choose a chat in the list, through its drawer where that is folded away."""
    if await page.locator("#menu").is_visible():
        await page.click("#menu")
    await page.locator(f'#buflist li[data-thread="{thread}"] .open').click()
    await expect(page.locator("#rank")).to_be_visible()


async def _panel(page: Page) -> Locator:
    """Open the panel from its icon; returns it once the settings show."""
    await page.click("#policy-btn")
    await expect(page.locator("#cp-main")).to_be_visible()
    return page.locator("#chat-panel")


async def _saved(page: Page, words: str = "Saved") -> None:
    """Wait for the panel to say a save, and put that away so the next one shows."""
    pill = page.locator("#cp-said")
    await expect(pill).to_have_class("shown")
    await expect(pill).to_contain_text(words)
    await pill.evaluate("e => e.classList.remove('shown')")


async def _refused(page: Page, words: str) -> None:
    """Wait for the notice of a change that was not saved, and take it away."""
    await expect(page.locator("#toast")).to_contain_text(words)
    await page.evaluate("document.getElementById('toast').textContent = ''")


async def _add(page: Page, group: str) -> None:
    """Choose a permission group in the search beside the chips."""
    await page.click("#cp-add")
    await page.get_by_role("option", name=re.compile(rf"^{group}\b")).click()


def _question(page: Page, title: str = "Give other people more?") -> Locator:
    """The yes the panel asks for where the change was made."""
    return page.get_by_role("group", name=title)


async def _pick(row: Locator, choice: str) -> None:
    await row.get_by_role("radio", name=choice, exact=True).check(force=True)


@needs_node
async def test_every_built_in_tool_has_a_title(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, sock_path: Path
) -> None:
    names: set[str] = set()
    register = ToolRegistry.register

    def capture(self: ToolRegistry, tool: Tool, **kwargs: Any) -> None:
        names.add(tool.spec.name)
        register(self, tool, **kwargs)

    monkeypatch.setattr(ToolRegistry, "register", capture)
    # iMessage on, so the tool that sets its chats up is registered too.
    config = live_config(tmp_path, sock_path, imessage_enabled=True)
    await build_app(config, FakeProvider([]))

    titled = run_js(
        read("tools_pure.js")
        + "\nprocess.stdout.write(JSON.stringify(Object.keys(TOOL_TITLES)));"
    )
    assert set(titled) == {name for name in names if not name.startswith("mcp_")}


async def test_the_icon_opens_the_panel_and_in_the_same_corner_puts_it_away(
    cockpit: Open,
) -> None:
    async with cockpit() as (_, page):
        icon = page.get_by_role("button", name="Settings for Research")
        before = await page.evaluate(CORNER)
        await icon.click()
        panel = page.get_by_role("complementary", name="Settings for Research")
        await expect(panel).to_be_visible()
        await expect(icon).to_have_attribute("aria-expanded", "true")
        assert await page.evaluate(CORNER) == before
        # The chat stays usable beside it.
        await page.fill("#input", "hello")
        await icon.click()
        await expect(panel).to_be_hidden()
        await expect(icon).to_have_attribute("aria-expanded", "false")


async def test_the_panel_follows_the_chat_and_goes_away_for_a_page(
    cockpit: Open,
) -> None:
    async with cockpit() as (app, page):
        await _squads(app).insert("crew", "web:Trip", made=False, member=None)
        panel = await _panel(page)
        await page.click("#cp-each")
        await _go(page, "web:Trip")
        await expect(panel).to_have_accessible_name("Settings for Trip")
        await expect(panel.locator("h2")).to_have_text("Trip")
        await expect(page.locator("#cp-main")).to_be_visible()

        await page.click("#settings-open")
        await expect(panel).to_be_hidden()
        await expect(page.locator("#policy-btn")).to_be_hidden()
        await expect(page.locator("#rank")).to_be_hidden()

        await _go(page, "web:Trip")
        await expect(panel).to_be_hidden()
        await _panel(page)
        # A squad's own settings take the chat's place in the open panel.
        await page.locator("#buflist .squad-name").click()
        await expect(panel).to_have_accessible_name("Settings for Squad crew")
        await expect(page.locator("#cp-squad")).to_be_visible()
        await expect(page.locator("#cp-main")).to_be_hidden()


async def test_escape_goes_back_a_level_then_closes_to_the_icon(cockpit: Open) -> None:
    async with cockpit() as (_, page):
        panel = await _panel(page)
        await page.click("#cp-each")
        await expect(page.locator("#cp-tools")).to_be_visible()
        await page.keyboard.press("Escape")
        await expect(page.locator("#cp-main")).to_be_visible()
        await expect(page.locator("#cp-each")).to_be_focused()
        await page.click("#cp-rename")
        await page.keyboard.press("Escape")
        await expect(page.locator("#cp-rename")).to_be_focused()
        await page.keyboard.press("Escape")
        await expect(panel).to_be_hidden()
        await expect(page.locator("#policy-btn")).to_be_focused()


async def test_the_chat_list_folds_into_its_drawer_only_while_the_panel_needs_room(
    cockpit: Open,
) -> None:
    async with cockpit({"width": 900, "height": 800}) as (_, page):
        chats, menu = page.locator("#buffers"), page.locator("#menu")
        await expect(chats).to_be_visible()
        panel = await _panel(page)
        await expect(chats).to_be_hidden()
        await expect(page.locator("#input")).to_be_visible()
        await menu.click()
        await expect(chats).to_be_visible()
        await page.keyboard.press("Escape")  # the drawer's, not the panel's
        await expect(chats).to_be_hidden()
        await expect(panel).to_be_visible()
        assert await page.evaluate(SPILLING) == []
        await page.click("#policy-btn")
        await expect(chats).to_be_visible()
        await expect(menu).to_be_hidden()


async def test_on_a_phone_the_panel_covers_the_screen_with_a_way_back(
    cockpit: Open,
) -> None:
    async with cockpit(PHONE) as (_, page):
        await expect(page.locator("#model")).to_be_hidden()  # room for the mark
        panel = await _panel(page)
        assert await panel.bounding_box() == {"x": 0, "y": 0, **PHONE}
        assert await page.evaluate(SPILLING) == []
        await page.locator("#cp-end").scroll_into_view_if_needed()
        await expect(page.locator("#cp-delete")).to_be_in_viewport()
        await page.locator("#set-auto").select_option("true")
        await _saved(page)  # said where the owner can see it
        await panel.get_by_role("button", name="Back to the chat").click()
        await expect(panel).to_be_hidden()
        await expect(page.locator("#policy-btn")).to_be_focused()


async def test_the_mark_names_the_groups_and_opens_the_panel_at_them(
    cockpit: Open,
) -> None:
    settings = "tools: {set: [basic, file-ops, texting]}\n"
    async with cockpit(settings=settings) as (_, page):
        mark = page.get_by_role("button", name="Permission groups: file-ops, basic")
        await expect(mark).to_have_text("file-ops")
        await expect(mark.locator(".swatch")).to_have_count(3)
        await page.locator("#policy-btn").focus()
        await page.keyboard.press("Shift+Tab")
        await page.keyboard.press("Shift+Tab")
        await expect(mark).to_be_focused()
        await expect(page.locator("#tip")).to_contain_text("file-ops, basic, texting")
        await mark.click()
        await expect(page.locator("#cp-groups-h")).to_be_focused()
        await expect(page.locator("#buflist .swatch")).to_have_count(0)


async def test_groups_are_added_and_removed_and_none_is_not_every_tool(
    cockpit: Open,
) -> None:
    async with cockpit() as (_, page):
        files = SessionFiles()
        await _panel(page)
        chips, total = page.locator(".cp-chip"), page.locator("#cp-total")
        await expect(chips).to_contain_text(["full"])
        await expect(total).to_contain_text("can use every tool.")

        await page.get_by_role("button", name="Remove full").click()
        # Not put away, as ``_saved`` does: its Undo is pressed below.
        await expect(page.locator("#cp-said")).to_contain_text("Removed full")
        await expect(chips).to_have_count(0)
        await expect(page.locator("#rank")).to_have_text("No permission group")
        await expect(page.locator("#cp-add")).to_be_focused()
        assert files.tools("web:Research") == {"set": []}
        await page.locator("#cp-said").get_by_role("button", name="Undo").click()
        await _saved(page, "Added full")

        # A chat holds several at once, and each goes by itself.
        await page.get_by_role("button", name="Remove full").click()
        await _saved(page, "Removed full")
        for group in ("developer", "basic"):
            await _add(page, group)
            await _saved(page, f"Added {group}")
        await expect(chips).to_have_count(2)
        await expect(chips.last).to_have_class(re.compile("covered"))
        await expect(page.locator("#cp-groups-notes")).to_contain_text(
            "basic adds nothing"
        )
        await expect(page.locator("#rank .swatch")).to_have_count(1)
        await _add(page, "full")
        await _saved(page, "Added full")
        await expect(chips).to_have_count(3)
        assert files.tools("web:Research") == {"set": ["developer", "basic", "full"]}

        await page.get_by_role("button", name="Remove developer").click()
        await _saved(page, "Removed developer")
        await expect(chips).to_contain_text(["full", "basic"])
        await expect(page.get_by_role("button", name="Remove basic")).to_be_focused()
        assert files.tools("web:Research") == {"set": ["basic", "full"]}


async def test_other_people_getting_powerful_tools_waits_for_a_yes_and_is_boxed(
    cockpit: Open,
) -> None:
    async with cockpit(thread=ANA) as (_, page):
        files = SessionFiles()
        await _panel(page)
        await expect(page.locator("#cp-steer")).to_be_hidden()
        ask = _question(page)
        await _add(page, "developer")
        await expect(ask).to_contain_text("Other people in this chat could newly")
        await expect(ask).to_contain_text("which newly gives")
        await ask.get_by_role("button", name="Cancel").click()
        await expect(ask).to_have_count(0)
        await expect(page.locator(".cp-chip")).to_contain_text(["texting"])
        assert files.tools(ANA) is None
        await _add(page, "developer")
        await ask.get_by_role("button", name="Add developer").click()
        await _saved(page, "Added developer")
        assert files.tools(ANA) == {"set": ["texting", "developer"]}

        box = page.locator("#cp-steer")
        await expect(box).to_contain_text("developer:")
        files.set_tools(ANA, {"shell": ["on"]})  # as an older panel did
        await box.get_by_role("button", name="Remove developer").click()
        await _saved(page, "Removed developer")
        await expect(box).not_to_contain_text("developer:")
        await expect(box).to_contain_text("Run commands, set here:")
        await box.get_by_role("button", name="Undo the change to Run commands").click()
        await _saved(page)
        await expect(box).to_be_hidden()

        for permission, wide, narrow in (
            ("Chats it can read", "All chats", "Its own"),
            ("Internet from the terminal", "Yes", "Ask"),
            ("Files it can reach", "Any file", "Own folder"),
        ):
            row = page.get_by_role("radiogroup", name=permission)
            await _pick(row, wide)
            # The choice waits: what counts now stays chosen until the yes.
            await expect(row.get_by_role("radio", name=narrow)).to_be_checked()
            await ask.get_by_role("button", name="Cancel").click()
            await expect(ask).to_have_count(0)
            await expect(row.get_by_role("radio", name=narrow)).to_be_checked()
            assert (
                not files.permissions(ANA).entries().get(permission.split()[0].lower())
            )
        row = page.get_by_role("radiogroup", name="Chats it can read")
        await _pick(row, "All chats")
        await ask.get_by_role("button", name="Allow it").click()
        await _saved(page)
        assert files.permissions(ANA).chats == "all"


async def test_a_tool_or_service_asks_before_other_people_get_more(
    cockpit: Open,
) -> None:
    settings = "tools: {set: [texting, developer], off: {shell: owner}}\n"
    async with cockpit(thread=ANA, settings=settings, service=True) as (_, page):
        files = SessionFiles()
        await _panel(page)
        await page.click("#cp-each")
        ask = _question(page)
        shell = page.locator('.cp-tool[data-name="shell"]')
        off = shell.get_by_role("radio", name="Off")
        await expect(off).to_be_checked()

        # Undo widens as much as On does.
        await shell.get_by_role("button", name="Undo").click()
        await expect(ask).to_contain_text("shell set to On")
        await ask.get_by_role("button", name="Cancel").click()
        await expect(off).to_be_checked()
        assert files.tools(ANA) == {
            "set": ["texting", "developer"],
            "off": {"shell": "owner"},
        }
        await _pick(shell, "Ask me each time")
        await expect(ask).to_contain_text("shell set to Ask")
        await page.keyboard.press("Escape")  # the question's, not the level's
        await expect(ask).to_have_count(0)
        await expect(off).to_be_checked()
        await _pick(shell, "On")
        await ask.get_by_role("button", name="Allow it").click()
        await _saved(page)
        await expect(shell.get_by_role("radio", name="On")).to_be_checked()
        for narrower in ("Ask me each time", "Off"):  # narrowing never asks
            await _pick(shell, narrower)
            await _saved(page)
            await expect(ask).to_have_count(0)

        # The whole service by its one switch.
        service = page.get_by_role("radiogroup", name="All of Testsrv")
        await _pick(service, "On")
        await expect(ask).to_contain_text("set to On")
        await ask.get_by_role("button", name="Cancel").click()
        await expect(service.get_by_role("radio", name="Off")).to_be_checked()
        await _pick(service, "On")
        await ask.get_by_role("button", name="Allow it").click()
        await _saved(page)
        head = page.locator(".cp-service-head")
        await expect(head).to_contain_text("2 on")
        await expect(head).to_contain_text("2 changed here")
        await head.get_by_role("button", name="Undo the changes to Testsrv").click()
        await _saved(page)
        await expect(head).to_contain_text("2 off")
        await expect(head).not_to_contain_text("changed here")

        # "Undo all" gives the shell back, so it asks; its Undo narrows again.
        await page.get_by_role("button", name="Undo every change").click()
        await ask.get_by_role("button", name="Allow it").click()
        await _saved(page, "Undone")
        await expect(shell.get_by_role("radio", name="On")).to_be_checked()


async def test_a_leftover_right_to_message_unasked_asks_before_it_counts_again(
    cockpit: Open,
) -> None:
    settings = "tools: {set: [], unasked: [send_msg]}\n"
    async with cockpit(thread=ANA, settings=settings) as (_, page):
        files = SessionFiles()
        await _panel(page)
        await _add(page, "texting")
        ask = _question(page)
        await expect(ask).to_contain_text("messaging your own chats without asking")
        await ask.get_by_role("button", name="Cancel").click()
        assert files.tools(ANA) == {"set": [], "unasked": ["send_msg"]}
        await page.click("#cp-each")
        row = page.locator('.cp-tool[data-name="send_msg"]')
        await row.get_by_role("button", name="Undo").click()
        await _saved(page)
        assert "unasked" not in (files.tools(ANA) or {})


async def test_a_yes_for_going_online_is_asked_in_your_own_chat_too(
    cockpit: Open,
) -> None:
    async with cockpit(settings="tools: {set: [developer]}\n") as (_, page):
        files = SessionFiles()
        await _panel(page)
        internet = page.get_by_role("radiogroup", name="Internet from the terminal")
        await _pick(internet, "Yes")
        ask = _question(page, "Let commands go online without asking?")
        await ask.get_by_role("button", name="Cancel").click()
        await expect(internet.get_by_role("radio", name="Ask")).to_be_checked()
        assert files.permissions("web:Research").internet is None


async def test_a_refused_choice_is_taken_back_when_another_read_overtakes(
    cockpit: Open,
) -> None:
    async with cockpit(thread=ANA) as (_, page):
        await _panel(page)
        # Opening it redraws too, which must not take the choice back by itself.
        await page.wait_for_function("!panelStale")
        held: list[Route] = []

        async def refuse(route: Route) -> None:
            await route.fulfill(status=409, body="no")

        async def hold_the_first(route: Route) -> None:
            if held:
                await route.continue_()
            held.append(route)

        await page.route("**/settings/permissions", refuse)
        await page.route("**/settings?*", hold_the_first)
        chosen = page.get_by_role("radio", name="All chats")
        async with page.expect_request("**/settings?*"):
            await chosen.check(force=True)
        await expect(chosen).to_be_checked()
        await page.evaluate("loadPanel()")  # as any news of the chats does
        await expect(page.get_by_role("radio", name="Its own")).to_be_checked()
        await held[0].continue_()


async def test_an_offer_to_undo_stays_with_the_chat_it_was_made_in(
    cockpit: Open,
) -> None:
    async with cockpit() as (_, page):
        await _panel(page)
        await page.get_by_role("button", name="Remove full").click()
        pill = page.locator("#cp-said")
        await expect(pill).to_contain_text("Removed full")
        await _go(page, "web:Trip")
        await expect(pill.get_by_role("button", name="Undo")).to_have_count(0)
        await expect(pill).not_to_have_class("shown")


async def test_a_permission_with_no_tool_to_use_it_says_so(cockpit: Open) -> None:
    async with cockpit(settings="tools: {set: []}\n") as (_, page):
        await _panel(page)
        box = page.locator("#cp-permissions")
        await expect(box).to_contain_text("Does nothing here: no terminal.")
        await expect(box).to_contain_text("Does nothing here: no file tools.")
        files = box.get_by_role("radiogroup", name="Files it can reach")
        await box.get_by_role("button", name="Show the tool").last.click()
        await expect(page.locator(".cp-tool")).to_contain_text(["Read files"])
        for name in ("Read files", "Run commands"):
            await page.fill("#set-filter", name)
            await _pick(page.locator(".cp-tool").first, "On")
            await _saved(page)
        await page.click("#cp-back")
        await expect(box).not_to_contain_text("Does nothing here")
        await _pick(files, "Own folder")
        await _saved(page)
        await expect(box).to_contain_text(
            "Commands in the terminal aren\u2019t held to this."
        )


async def test_a_group_that_is_gone_shows_dashed_and_can_be_removed(
    cockpit: Open,
) -> None:
    async with cockpit(settings="tools: {set: [gone, basic]}\n") as (_, page):
        await _panel(page)
        chip = page.locator(".cp-chip.gone")
        await expect(page.locator("#cp-groups-notes")).to_contain_text(
            "gone no longer exists"
        )
        await expect(chip).to_have_css("border-style", "dashed")
        await chip.get_by_role("button", name="Remove gone").click()
        await expect(chip).to_have_count(0)


async def test_each_tool_says_what_gives_it_and_what_was_changed_here(
    cockpit: Open,
) -> None:
    async with cockpit(settings="tools: {set: [developer]}\n") as (_, page):
        await _panel(page)
        await page.click("#cp-each")
        await page.fill("#set-filter", "SHELL")  # the real name, which no row shows
        row = page.locator(".cp-tool")
        await expect(row).to_have_count(1)
        await expect(row).to_contain_text("Run commands")
        await expect(row.locator(".cp-from")).to_have_text(["developer"])
        await expect(row).not_to_contain_text("shell")

        ask = row.get_by_role("radio", name="Ask me each time")
        await ask.focus()
        await page.keyboard.press("ArrowRight")
        await _saved(page)
        off = row.get_by_role("radio", name="Off")
        await expect(off).to_be_checked()
        await expect(off).to_be_focused()
        await expect(row).to_contain_text("Changed here")

        await row.get_by_role("button", name="Undo").click()
        await _saved(page)
        await expect(row.get_by_role("radio", name="On")).to_be_checked()
        await expect(row).not_to_contain_text("Changed here")
        await page.fill("#set-filter", "nothing like it")
        await expect(page.locator("#set-nothing")).to_be_visible()


@pytest.mark.parametrize("by", ["mouse", "keyboard"])
async def test_a_choice_far_down_leaves_the_panel_where_it_is(
    cockpit: Open, by: str
) -> None:
    async with cockpit() as (_, page):
        await _panel(page)
        await page.click("#cp-each")
        row = page.locator(".cp-tool", has=page.locator("input")).last
        off = row.locator('input[value="off"]')

        if by == "mouse":
            await row.locator(".set-state", has_text="Off").click()
        else:
            await off.focus()
            await page.keyboard.press("Space")

        # saved and drawn again, with the same radio focused and nothing else moved
        await _saved(page)
        await expect(off).to_be_checked()
        await expect(off).to_be_focused()
        assert await page.evaluate(
            "['chat-panel', 'pane', 'main'].map((id) => "
            "document.getElementById(id).scrollTop)"
        ) == [0, 0, 0]
        await expect(page.locator("#cp-title")).to_be_in_viewport()
        await expect(row).to_be_in_viewport()


async def test_a_permission_shows_where_it_comes_from_and_can_be_undone(
    cockpit: Open,
) -> None:
    async with cockpit() as (_, page):
        await _panel(page)
        box = page.locator("#cp-permissions")
        chats = box.get_by_role("radiogroup", name="Chats it can read")
        await expect(box).to_contain_text("Fromfull")
        await _pick(chats, "Its own")
        await _saved(page)
        await expect(box).to_contain_text("Changed here")
        await expect(page.locator("#cp-total")).not_to_contain_text("all chats")
        await box.get_by_role("button", name="Undo").click()
        await expect(box).to_contain_text("Fromfull")
        await expect(chats.get_by_role("radio", name="All chats")).to_be_checked()

        internet = box.get_by_role("radiogroup", name="Internet from the terminal")
        await expect(internet.get_by_role("radio", name="Ask")).to_be_checked()
        await _pick(internet, "Yes")
        ask = _question(page, "Let commands go online without asking?")
        await ask.get_by_role("button", name="Allow it").click()
        await _saved(page)
        await expect(box).to_contain_text("Changed here")
        await box.get_by_role(
            "button", name="Undo the change to internet from the terminal"
        ).click()
        await _saved(page)
        await expect(internet.get_by_role("radio", name="Ask")).to_be_checked()


async def test_unsaved_instructions_stay_with_their_chat(cockpit: Open) -> None:
    async with cockpit() as (_, page):
        path = SessionFiles().instructions_path("web:Research")
        text, icon = page.locator("#cp-instructions"), page.locator("#policy-btn")
        unsaved = page.locator("#unsaved")
        await _panel(page)
        await expect(page.locator("#cp-save")).to_be_disabled()
        await text.fill("Answer in French.")
        await expect(icon).to_have_accessible_name("Settings for Research. Not saved")
        await expect(unsaved).to_be_visible()

        await _go(page, "web:Trip")
        await expect(text).to_have_value("")
        await expect(unsaved).to_be_hidden()
        await _go(page, "web:Research")
        await expect(text).to_have_value("Answer in French.")
        await icon.click()
        await page.reload()
        await _go(page, "web:Research")
        await expect(unsaved).to_be_visible()
        await _panel(page)
        await expect(text).to_have_value("Answer in French.")

        # A lost connection keeps it, and a save once it is back takes it.
        await page.context.set_offline(True)
        await page.click("#cp-save")
        await _refused(page, "can't reach chief")
        await page.context.set_offline(False)
        await expect(text).to_have_value("Answer in French.")
        await page.click("#cp-save")
        await _saved(page)
        await expect(unsaved).to_be_hidden()
        assert path.read_text() == "Answer in French.\n"


async def test_the_count_allows_a_long_file_an_edit_no_longer(
    cockpit: Open,
) -> None:
    async with cockpit() as (_, page):
        path = SessionFiles().instructions_path("web:Research")
        path.parent.mkdir(parents=True)
        path.write_text("o" * 9000)
        text, count = page.locator("#cp-instructions"), page.locator("#cp-count")
        await page.reload()  # the panel's read on load was before the file
        await _go(page, "web:Research")
        await _panel(page)
        await expect(text).to_have_value("o" * 9000)
        await text.fill("n" * 9000)
        await expect(count).to_have_text("9000 of 8000. Not saved")
        # The server strips what is saved, so trailing blank space never counts.
        await text.fill("n" * 9000 + "  \n\n")
        await expect(count).to_have_text("9000 of 8000. Not saved")
        await text.fill("n" * 9001)
        await expect(count).to_contain_text("can\u2019t be saved")


async def test_instructions_that_changed_meanwhile_are_not_overwritten(
    cockpit: Open,
) -> None:
    async with cockpit() as (_, page):
        path = SessionFiles().instructions_path("web:Research")
        text = page.locator("#cp-instructions")
        await _panel(page)
        await text.fill("mine")
        path.parent.mkdir(parents=True)
        path.write_text("theirs\n")
        await page.click("#cp-save")
        await _refused(page, "changed since")
        assert path.read_text() == "theirs\n"
        await expect(text).to_have_value("mine")
        await expect(page.locator("#cp-instructions-problem")).to_be_visible()
        await page.click("#cp-discard")
        await expect(text).to_have_value("theirs")
        await expect(page.locator("#unsaved")).to_be_hidden()


async def test_every_other_setting_saves_at_once(cockpit: Open) -> None:
    settings = "allow: [web_search]\nask: ['shell: git push']\n"
    # A window that is only assumed would lower nothing.
    known = {"test-model": 60_000}
    async with cockpit(settings=settings, compaction_windows=known) as (_, page):
        files = SessionFiles()
        await _panel(page)
        await page.click("#cp-rename")
        await page.fill("#cp-name-box", "Field notes")
        await page.keyboard.press("Enter")
        await expect(page.locator("#title")).to_have_text("Field notes")
        await expect(page.locator("#cp-title")).to_have_text("Field notes")
        await expect(page.locator("#chat-panel")).to_have_accessible_name(
            "Settings for Field notes"
        )
        await _saved(page)

        await page.locator("#cp-effort").select_option("high")
        await _saved(page)
        assert files.effort("web:Research") == "high"
        limit = page.locator("#cp-limit")
        await limit.fill("a lot")
        await limit.press("Enter")
        await _refused(page, "Not saved")
        await limit.fill("100k")  # more than this model's 60k takes
        await limit.press("Enter")
        await expect(limit).to_have_value("57k")
        await _saved(page, "test-model holds 60k, so this was lowered to 57k.")
        assert files.autocompact("web:Research") is not None

        await page.locator("#set-auto").select_option("true")
        await _saved(page)
        assert files.auto("web:Research") is True
        for rule in ("web_search", "shell: git push"):
            await page.get_by_role("button", name=f"Forget {rule}").click()
            await _saved(page)
        await expect(page.locator("#set-always-block")).to_be_hidden()
        await expect(page.locator("#set-ask-block")).to_be_hidden()

        await page.click("#cp-see summary")
        await page.locator("#pol-results").select_option("inline")
        await _saved(page)
        await expect(page.locator("#pol-src")).to_have_text("Changed for this chat.")

        ask = _question(page, "Delete \u201cField notes\u201d?")
        await page.click("#cp-delete")
        await ask.get_by_role("button", name="Cancel").click()
        await expect(page.locator("#title")).to_have_text("Field notes")
        await page.click("#cp-delete")
        await ask.get_by_role("button", name="Delete").click()
        await expect(page.locator("#title")).to_have_text("Main")
        await expect(page.locator("#cp-kept")).to_contain_text("can\u2019t be deleted")


async def test_delete_asks_about_the_commands_a_chat_has_scheduled(
    cockpit: Open,
) -> None:
    async with cockpit(thread="web:Trip") as (app, page):
        kept = await app.cron_service.create(
            description="backup",
            spec="@every 60",
            wake_channel="web",
            wake_thread="web:Trip",
            command="ls",
        )
        await _panel(page)
        await page.click("#cp-delete")
        ask = page.locator("#ask")
        await expect(ask.locator("#ask-question")).to_contain_text(
            "Delete scheduled commands from this session?"
        )
        await ask.get_by_role("button", name="No", exact=True).click()
        await expect(page.locator("#title")).to_have_text("Main")
        assert [row.id for row in await app.cron_service.list_enabled()] == [kept]


async def test_a_finished_chat_can_only_be_read(cockpit: Open) -> None:
    async with cockpit() as (app, page):
        member = ("web:Research", False)
        await _squads(app).insert("crew", "web:Trip", made=False, member=member)
        [crew] = await _squads(app).all()
        await app.cleanup._finished.finish(crew, "web:Research", time.time(), [], [])
        await page.reload()
        await page.click("#finished summary")
        await page.locator("#finished li .open").click()
        panel = await _panel(page)
        await expect(page.locator("#cp-notices")).to_contain_text("finished")
        await expect(page.locator("#cp-made")).to_contain_text("In squad crew")
        await expect(page.locator("#pol-src")).not_to_be_empty()
        await expect(page.locator("#cp-squad")).to_be_hidden()
        # What only looks around stays usable.
        usable = panel.locator(
            "input:not(:disabled, [readonly]), select:not(:disabled),"
            " textarea:not([readonly]), button:not(:disabled, .cp-look)"
        )
        ids = await usable.evaluate_all(
            "(all) => all.filter((c) => !c.closest('#cp-squad')).map((c) => c.id)"
        )
        assert ids == ["cp-leave", "cp-back", "cp-each", "cp-discard", "set-filter"]
        await expect(page.locator("#cp-add, .cp-minus")).to_have_count(0)
        await page.click("#cp-each")
        await expect(page.locator("#set-tools input").first).to_be_disabled()
        await expect(page.locator("#set-tools input:not(:disabled)")).to_have_count(0)


async def test_a_broken_settings_file_says_how_to_fix_it(cockpit: Open) -> None:
    async with cockpit(settings="ask: [shell\nauto: yes: no\n") as (_, page):
        await _panel(page)
        await expect(page.locator("#cp-notices")).to_contain_text(SETTINGS_FILE)
        await expect(page.locator("#cp-permissions")).not_to_contain_text("Changed")
        for control in ("#set-auto", "#cp-add", "#cp-model", "#cp-rename"):
            await expect(page.locator(control)).to_be_disabled()
        await expect(page.locator("#cp-instructions")).to_be_editable()
        await expect(page.locator("#cp-delete")).to_be_enabled()
        await page.click("#cp-each")
        choices = page.locator("#set-tools .cp-seg").first
        await expect(choices.locator("input").first).to_be_disabled()
        await expect(choices).to_have_css("opacity", "0.55")


async def test_a_new_chat_gets_its_settings_with_its_first_message(
    cockpit: Open,
) -> None:
    provider = FakeProvider([text_turn("hi")])
    async with cockpit(provider=provider) as (_, page):
        await _panel(page)
        await page.click("#newbuf")
        await expect(page.locator("#cp-none")).to_contain_text("first message")
        await expect(page.locator("#cp-main")).to_be_hidden()
        await page.fill("#input", "Plan the garden")
        await page.press("#input", "Enter")
        await expect(page.locator("#cp-main")).to_be_visible()
        await expect(page.locator("#cp-title")).to_have_text(
            re.compile("Plan the garden")
        )
        await expect(page.locator("#pol-guard")).to_be_enabled()
