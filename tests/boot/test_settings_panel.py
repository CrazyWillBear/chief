"""The tools-and-rules panel: every built-in tool has a title, and in a real browser
the phone's scroll reaches Close, the sections sit in order, and a locked chat
looks locked. The browser tests are marked ``browser`` like the other e2e tests."""

from pathlib import Path
from typing import Any

import pytest
from playwright.async_api import Browser, Page, ViewportSize, expect

from chief.boot.app import build_app
from chief.persistence.session_dirs import session_dir
from chief.persistence.session_files import SETTINGS_FILE
from chief.tools.registry import Tool, ToolRegistry
from chief.web.assets import read
from tests.boot.browser import live_config, login, serving
from tests.boot.test_e2e_squads import browser
from tests.fakes import FakeProvider
from tests.node_js import needs_node, run_js

__all__ = ["browser"]  # fixture

pytestmark = [
    pytest.mark.browser,
    pytest.mark.timeout(120),
    pytest.mark.asyncio(loop_scope="module"),  # the loop its Chromium runs on
]

PHONE: ViewportSize = {"width": 390, "height": 844}
DESKTOP: ViewportSize = {"width": 1280, "height": 500}


def _seed(thread: str, text: str) -> None:
    """Write a chat's settings file in the running daemon's home (its cwd)."""
    folder = session_dir(thread)
    folder.mkdir(parents=True, exist_ok=True)
    (folder / SETTINGS_FILE).write_text(text)


async def _open_panel(page: Page, chat: str) -> None:
    await page.evaluate("document.getElementById('tools-panel').close()")
    menu = page.locator("#menu")
    if await menu.is_visible() and not await page.evaluate(
        "document.body.classList.contains('drawer')"
    ):
        await menu.click()
    await page.locator(f'#buflist li[data-thread="web:{chat}"] .open').click()
    await page.evaluate("document.getElementById('set-open').click()")
    await expect(page.locator("#set-tools .set-row").first).to_be_visible()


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
    await build_app(live_config(tmp_path, sock_path), FakeProvider([]))

    titled = run_js(
        read("tools_pure.js")
        + "\nprocess.stdout.write(JSON.stringify(Object.keys(TOOL_TITLES)));"
    )
    assert set(titled) == {name for name in names if not name.startswith("mcp_")}


async def test_on_a_phone_the_end_of_the_panel_shows_its_close_button(
    tmp_path: Path, sock_path: Path, browser: Browser
) -> None:
    async with serving(live_config(tmp_path, sock_path), FakeProvider([])) as (
        app,
        base,
    ):
        await app.store.ensure_session("web:Research", "web")
        page = await browser.new_page(viewport=PHONE)
        await login(page, base)
        await _open_panel(page, "Research")

        await page.evaluate("document.getElementById('set-body').scrollTop = 1e6")
        gap = await page.evaluate(
            """() => {
              const body = document.getElementById('set-body').getBoundingClientRect();
              const rows = document.querySelectorAll('#set-tools .set-row');
              return body.bottom - rows[rows.length - 1].getBoundingClientRect().bottom;
            }"""
        )
        assert gap < 24
        await expect(page.locator("#set-tools .set-row").last).to_be_in_viewport()
        await expect(page.locator("#set-close")).to_be_in_viewport()
        await page.close()


async def test_the_panel_opens_at_the_top_with_an_empty_filter(
    tmp_path: Path, sock_path: Path, browser: Browser
) -> None:
    async with serving(live_config(tmp_path, sock_path), FakeProvider([])) as (
        app,
        base,
    ):
        await app.store.ensure_session("web:Research", "web")
        page = await browser.new_page(viewport=DESKTOP)
        await login(page, base)
        await _open_panel(page, "Research")
        await page.evaluate("document.getElementById('set-body').scrollTop = 1e6")
        await page.locator("#set-filter").fill("shell")
        await page.evaluate("document.getElementById('set-close').click()")

        await _open_panel(page, "Research")

        assert await page.evaluate("document.getElementById('set-body').scrollTop") == 0
        assert await page.input_value("#set-filter") == ""
        await page.close()


async def test_a_chat_with_several_lists_shows_them_all_and_locks_the_select(
    tmp_path: Path, sock_path: Path, browser: Browser
) -> None:
    async with serving(live_config(tmp_path, sock_path), FakeProvider([])) as (
        app,
        base,
    ):
        await app.store.ensure_session("web:Research", "web")
        await app.store.ensure_session("web:Plain", "web")
        _seed("web:Research", "tools: {set: [basic, file-ops]}\n")
        page = await browser.new_page(viewport=DESKTOP)
        await login(page, base)
        select = page.locator("#set-list")

        await _open_panel(page, "Research")
        await expect(select).to_have_value("basic and file-ops")
        await expect(select).to_be_disabled()

        await _open_panel(page, "Plain")
        await expect(select).to_have_value("")
        await expect(select).to_be_enabled()
        await page.close()


async def test_the_rules_come_first_and_an_empty_list_is_left_out(
    tmp_path: Path, sock_path: Path, browser: Browser
) -> None:
    async with serving(live_config(tmp_path, sock_path), FakeProvider([])) as (
        app,
        base,
    ):
        await app.store.ensure_session("web:Trip", "web")
        _seed("web:Trip", "allow:\n  - web_search\nask:\n  - shell\n")
        await app.store.ensure_session("web:Research", "web")
        page = await browser.new_page(viewport=DESKTOP)
        await login(page, base)

        await _open_panel(page, "Trip")
        in_order = await page.evaluate(
            """() => {
              const ids = ['#set-auto', '#set-always-block', '#set-ask-block',
                '#set-filter', '#set-tools'];
              const els = ids.map((s) => document.querySelector(s));
              const follows = (a, b) =>
                (a.compareDocumentPosition(b) & Node.DOCUMENT_POSITION_FOLLOWING) > 0;
              return els.slice(1).every((el, i) => follows(els[i], el));
            }"""
        )
        assert in_order

        await _open_panel(page, "Research")
        await expect(page.locator("#set-always-block")).to_be_hidden()
        await expect(page.locator("#set-ask-block")).to_be_hidden()
        await page.close()


async def test_a_chat_whose_file_cannot_be_used_shows_its_path_and_dims_its_choices(
    tmp_path: Path, sock_path: Path, browser: Browser
) -> None:
    async with serving(live_config(tmp_path, sock_path), FakeProvider([])) as (
        app,
        base,
    ):
        await app.store.ensure_session("web:Garden", "web")
        _seed("web:Garden", "ask: [shell\nauto: yes: no\n")
        page = await browser.new_page(viewport=DESKTOP)
        await login(page, base)

        await _open_panel(page, "Garden")

        await expect(page.locator("#set-notices .set-notice")).to_contain_text(
            SETTINGS_FILE
        )
        await expect(page.locator("#set-auto")).to_be_disabled()
        await expect(
            page.locator("#set-tools input[type=radio]").first
        ).to_be_disabled()
        opacity = await page.evaluate(
            "getComputedStyle(document.querySelector('#set-tools .set-state')).opacity"
        )
        assert float(opacity) < 1
        await page.close()


async def test_a_row_is_one_line_with_a_plain_title_and_full_choice_names(
    tmp_path: Path, sock_path: Path, browser: Browser
) -> None:
    async with serving(live_config(tmp_path, sock_path), FakeProvider([])) as (
        app,
        base,
    ):
        await app.store.ensure_session("web:Research", "web")
        page = await browser.new_page(viewport=DESKTOP)
        await login(page, base)
        await _open_panel(page, "Research")

        row = page.locator('#set-tools .set-row[data-name="restart"]')
        await expect(row.locator(".set-name")).to_have_text("Restart chief")
        await expect(row.get_by_text("Ask", exact=True)).to_be_visible()
        await expect(row.get_by_role("radio", name="Ask me each time")).to_have_count(1)
        assert await row.evaluate("el => el.getBoundingClientRect().height") < 60
        await page.close()


@pytest.mark.parametrize("by", ["mouse", "keyboard"])
async def test_a_choice_far_down_leaves_the_panel_where_it_is(
    tmp_path: Path, sock_path: Path, browser: Browser, by: str
) -> None:
    async with serving(live_config(tmp_path, sock_path), FakeProvider([])) as (
        app,
        base,
    ):
        await app.store.ensure_session("web:Research", "web")
        page = await browser.new_page(viewport=DESKTOP)
        await login(page, base)
        await _open_panel(page, "Research")
        row = page.locator("#set-tools .set-row", has=page.locator("input")).last
        off = row.locator('input[value="off"]')

        if by == "mouse":
            await row.locator(".set-state", has_text="Off").click()
        else:
            await off.focus()
            await page.keyboard.press("Space")

        # saved and drawn again, with the same radio focused
        await expect(off).to_be_checked()
        await expect(off).to_be_focused()
        assert await page.locator("#tools-panel").evaluate("d => d.scrollTop") == 0
        await expect(page.locator("#tools-title")).to_be_in_viewport()
        await expect(row).to_be_in_viewport()
        await page.close()
