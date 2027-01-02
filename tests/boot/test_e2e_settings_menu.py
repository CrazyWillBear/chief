"""The Settings page's side menu, in a real browser against a live daemon."""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path

import pytest
from playwright.async_api import Browser, FloatRect, Locator, Page, ViewportSize, expect

from tests.boot.browser import live_config, login, open_settings, serving
from tests.boot.test_e2e_permission_groups import (
    DESKTOP,
    SPILLING,
    _make,
    _row,
)
from tests.boot.test_e2e_permission_groups import _settings as _groups
from tests.boot.test_e2e_squads import browser
from tests.boot.test_settings_panel import PHONE
from tests.fakes import FakeProvider

__all__ = ["browser"]  # fixture

pytestmark = [
    pytest.mark.browser,
    pytest.mark.timeout(120),
    pytest.mark.asyncio(loop_scope="module"),  # the loop its Chromium runs on
]

# each entry's words, its section's id, and something the section loads
SECTIONS = [
    ("Profiles", "#st-profiles", "#pr-table tbody"),
    ("Agents", "#st-agents", "#ag-new"),
    ("Permission groups", "#st-groups", "#pg-list > li"),
    ("Classifiers", "#st-classifiers", "#cl-key:not(:empty)"),
    ("Personality & instructions", "#st-prompts", "#pf-soul:enabled"),
    ("Accessibility", "#st-accessibility", "#ax-form :checked"),
]
SIDEWAYS = "() => document.documentElement.scrollWidth - innerWidth"
# who cuts off the focused element's outline: ancestors that clip their overflow
RING_CUT = """() => {
  const it = document.activeElement, style = getComputedStyle(it);
  const ring = parseFloat(style.outlineOffset) + parseFloat(style.outlineWidth);
  const r = it.getBoundingClientRect(), cut = [];
  for (let up = it.parentElement; up; up = up.parentElement){
    if (getComputedStyle(up).overflow === "visible") continue;
    const edge = up.getBoundingClientRect(), left = edge.left + up.clientLeft,
      top = edge.top + up.clientTop;
    if (r.left - ring < left || r.top - ring < top
        || r.right + ring > left + up.clientWidth
        || r.bottom + ring > top + up.clientHeight) cut.push(up.id || up.tagName);
  }
  return cut;
}"""


@asynccontextmanager
async def _settings(
    tmp_path: Path, sock_path: Path, browser: Browser, size: ViewportSize = DESKTOP
) -> AsyncIterator[Page]:
    async with serving(live_config(tmp_path, sock_path), FakeProvider([])) as (_, base):
        page = await browser.new_page(viewport=size)
        await login(page, base)
        await open_settings(page)
        yield page
        await page.close()


def _entry(page: Page, name: str) -> Locator:
    menu = page.get_by_role("tablist", name="Settings sections")
    return menu.get_by_role("tab", name=name)


async def _box(page: Page, selector: str) -> FloatRect:
    box = await page.locator(selector).bounding_box()
    assert box
    return box


async def _expect_open(page: Page, open_name: str) -> None:
    for name, section, loaded in SECTIONS:
        chosen = name == open_name
        await expect(_entry(page, name)).to_have_attribute(
            "aria-selected", str(chosen).lower()
        )
        if chosen:
            await expect(page.locator(loaded).first).to_be_visible()
        else:
            await expect(page.locator(section)).to_be_hidden()


async def test_each_entry_of_the_side_menu_opens_its_section(
    tmp_path: Path, sock_path: Path, browser: Browser
) -> None:
    async with _settings(tmp_path, sock_path, browser) as page:
        chats, menu, body = [
            await _box(page, s) for s in ("#buffers", "#st-tabs", "#st-body")
        ]
        assert chats["x"] + chats["width"] <= menu["x"] + 1
        assert menu["x"] + menu["width"] <= body["x"] + 1
        assert body["x"] + body["width"] >= DESKTOP["width"] - 1
        for name, _, _ in SECTIONS:
            await _entry(page, name).click()
            await _expect_open(page, name)


@pytest.mark.parametrize("size", [DESKTOP, PHONE], ids=["desktop", "phone"])
async def test_the_menu_works_by_keyboard(
    tmp_path: Path, sock_path: Path, browser: Browser, size: ViewportSize
) -> None:
    async with _settings(tmp_path, sock_path, browser, size) as page:
        await expect(page.get_by_role("tablist")).to_have_attribute(
            "aria-orientation", "vertical"
        )
        await page.focus("#st-tab-profiles")
        for key, name in (
            ("ArrowDown", "Agents"),
            ("ArrowDown", "Permission groups"),
            ("ArrowDown", "Classifiers"),
            ("ArrowDown", "Personality & instructions"),
            ("ArrowDown", "Accessibility"),
            ("ArrowDown", "Profiles"),
            ("ArrowUp", "Accessibility"),
            ("Home", "Profiles"),
            ("End", "Accessibility"),
            ("ArrowLeft", "Personality & instructions"),
            ("ArrowLeft", "Classifiers"),
            ("ArrowLeft", "Permission groups"),
        ):
            await page.keyboard.press(key)
            await expect(_entry(page, name)).to_be_focused()
            await expect(_entry(page, name)).to_have_css("outline-style", "solid")
            assert await page.evaluate(RING_CUT) == [], name
            await _expect_open(page, name)
        await page.keyboard.press("Tab")  # out of the menu, into the section
        assert await page.evaluate("!!document.activeElement.closest('#st-groups')")


async def test_a_link_lands_in_its_section_at_the_top(
    tmp_path: Path, sock_path: Path, browser: Browser
) -> None:
    short: ViewportSize = {"width": 1280, "height": 260}
    async with _settings(tmp_path, sock_path, browser, short) as page:
        body = page.locator("#st-body")
        await page.evaluate("openSettings('groups')")
        await _expect_open(page, "Permission groups")
        await body.evaluate("e => e.scrollTop = 200")
        await _entry(page, "Profiles").click()
        assert await body.evaluate("e => e.scrollTop") == 0

        await page.locator("#buflist li .open").first.click()
        await expect(page.locator("#settingspage")).to_be_hidden()
        await page.evaluate("openSettings('classifiers')")
        await _expect_open(page, "Classifiers")


async def test_on_a_phone_the_menu_is_a_block_above_the_section(
    tmp_path: Path, sock_path: Path, browser: Browser
) -> None:
    async with _settings(tmp_path, sock_path, browser, PHONE) as page:
        menu, body = await _box(page, "#st-tabs"), await _box(page, "#st-body")
        assert menu["y"] + menu["height"] <= body["y"] + 1
        assert menu["width"] > PHONE["width"] * 0.8
        for name, _, _ in SECTIONS:
            await _entry(page, name).click()
            await _expect_open(page, name)
            assert await page.evaluate(SPILLING) == [], name
            assert await page.evaluate(SIDEWAYS) <= 0, name


async def test_a_group_row_keeps_room_for_its_words_at_every_width(
    tmp_path: Path, sock_path: Path, browser: Browser
) -> None:
    async with _groups(tmp_path, sock_path, browser) as (_, page):
        await _make(page, "diary", "Reply")  # a user-made group has the most buttons
        words = page.locator(f"{_row(page, 'diary')} .pg-words")
        for width in (390, 761, 901, 950, 1000, 1100, 1280):
            await page.set_viewport_size({"width": width, "height": 900})
            await page.wait_for_function(  # the chat list turns into a drawer
                "w => document.documentElement.matches('.narrow') === w <= 760",
                arg=width,
            )
            box = await words.bounding_box()
            assert box and box["width"] >= min(240, width - 160), (width, box)
            assert await page.evaluate(SPILLING) == [], width
