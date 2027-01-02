"""The Accessibility settings, in real browsers against a live daemon."""

import re
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path

import pytest
from playwright.async_api import Browser, Page, expect

from chief.web.assets import STYLES
from tests.boot.browser import PASSWORD, live_config, login, open_settings, serving
from tests.boot.test_e2e_squads import browser
from tests.fakes import FakeProvider
from tests.web.test_colour_schemes import TEXT_CONTRAST, contrast

__all__ = ["browser"]  # fixture

pytestmark = [
    pytest.mark.browser,
    pytest.mark.timeout(120),
    pytest.mark.asyncio(loop_scope="module"),  # the loop its Chromium runs on
]

ROOT = "document.documentElement"
# whether anything on the page, pseudo-elements too, would animate or transition
MOVING = """() => {
  const moving = [];
  for (const node of document.querySelectorAll("*"))
    for (const pseudo of [null, "::before", "::after", "::details-content"]){
      const style = getComputedStyle(node, pseudo);
      if (style.animationName !== "none"
          || style.transitionDuration.split(", ").some((d) => d !== "0s"))
        moving.push(node.id || node.tagName);
    }
  return moving.length;
}"""
PULL = "() => document.getElementById('theme').style.getPropertyValue('--x')"


@asynccontextmanager
async def _chief(tmp_path: Path, sock_path: Path) -> AsyncIterator[str]:
    async with serving(live_config(tmp_path, sock_path), FakeProvider([])) as (_, base):
        yield base


async def _settled(page: Page) -> None:
    """Wait for the chat's header: its button arrives late and moves ``#theme``."""
    await expect(page.locator("#policy-btn")).to_be_visible()


async def _signed_in(browser: Browser, base: str) -> Page:
    """A browser of its own, with its own cookies and storage: a second device."""
    page = await (await browser.new_context()).new_page()
    await login(page, base)
    await _settled(page)
    return page


async def _open_section(page: Page) -> None:
    await open_settings(page)
    await page.get_by_role("tab", name="Accessibility").click()


async def _pull(page: Page) -> str:
    """Move the mouse over a magnet's corner, and say how far it was pulled."""
    box = await page.locator("#theme").bounding_box()
    assert box
    await page.mouse.move(box["x"] + 4, box["y"] + 4)
    await page.mouse.move(box["x"] + 6, box["y"] + 6)
    return str(await page.evaluate(PULL))


async def test_a_choice_saved_in_one_browser_shows_in_another(
    tmp_path: Path, sock_path: Path, browser: Browser
) -> None:
    async with _chief(tmp_path, sock_path) as base:
        first = await _signed_in(browser, base)
        second = await _signed_in(browser, base)
        colour = f"getComputedStyle({ROOT}).getPropertyValue('--bad')"
        standard = await second.evaluate(colour)
        assert await second.evaluate(MOVING) > 0
        assert await _pull(second) != ""

        await _open_section(first)
        await first.get_by_role("radio", name="Reduced").check()
        await first.get_by_role("radio", name="Red-green").check()
        for name, value in (("motion", "reduced"), ("colours", "red-green")):
            await expect(first.locator("html")).to_have_attribute(f"data-{name}", value)
        await second.reload()

        await expect(second.locator("html")).to_have_attribute("data-motion", "reduced")
        assert await second.evaluate(colour) != standard
        await _settled(second)
        assert await second.evaluate(MOVING) == 0
        assert await _pull(second) == ""
        await _open_section(second)
        for name in ("Reduced", "Red-green"):
            await expect(second.get_by_role("radio", name=name)).to_be_checked()


async def test_the_page_arrives_already_drawn_as_chosen(
    tmp_path: Path, sock_path: Path, browser: Browser
) -> None:
    async with _chief(tmp_path, sock_path) as base:
        page = await _signed_in(browser, base)
        await _open_section(page)
        await page.get_by_role("radio", name="Reduced").check()
        await page.get_by_role("radio", name="No colour").check()
        await expect(page.locator("html")).to_have_attribute("data-colours", "none")

        # what the server sends, before any script of the page has run
        sent = await (await page.request.get(base)).text()
        assert '<html lang="en" data-motion="reduced" data-colours="none">' in sent

        signed_out = await (await browser.new_context()).new_page()
        await signed_out.goto(base)
        root = signed_out.locator("html")
        await expect(root).to_have_attribute("data-motion", "reduced")
        assert await root.get_attribute("data-colours") is None
        await signed_out.fill("input[name=password]", PASSWORD + "x")
        await signed_out.click("button")
        await expect(signed_out.get_by_role("alert")).to_be_visible()
        await expect(root).to_have_attribute("data-motion", "reduced")


async def test_same_as_my_device_leaves_motion_to_the_device(
    tmp_path: Path, sock_path: Path, browser: Browser
) -> None:
    async with _chief(tmp_path, sock_path) as base:
        page = await _signed_in(browser, base)
        await _open_section(page)
        await expect(
            page.get_by_role("radio", name="Same as my device")
        ).to_be_checked()
        assert await page.evaluate(MOVING) > 0

        await page.emulate_media(reduced_motion="reduce")

        assert await page.evaluate(MOVING) == 0


async def test_the_section_works_by_keyboard_and_names_its_previews(
    tmp_path: Path, sock_path: Path, browser: Browser
) -> None:
    async with _chief(tmp_path, sock_path) as base:
        page = await _signed_in(browser, base)
        await _open_section(page)
        for group in ("Motion", "Colours"):
            await expect(page.get_by_role("group", name=group)).to_be_visible()
        for name in ("Standard", "Red-green", "Blue-yellow", "No colour"):
            preview = page.get_by_role("img", name=f"{name} preview")
            await expect(preview).to_be_visible()
            await expect(preview).to_contain_text("Error")
            held = await preview.locator(".part").evaluate_all(
                "parts => parts.map((part) => part.dataset.part)"
            )
            assert held == await page.evaluate("ROOM_PARTS.map(([key]) => key)")

        for name, kind in (
            ("Red-green", "protanopia, deuteranopia"),
            ("Blue-yellow", "tritanopia"),
            ("No colour", "achromatopsia"),
        ):
            radio = page.get_by_role("radio", name=name)
            await expect(radio).to_have_accessible_description(re.compile(kind))

        await page.get_by_role("radio", name="Standard").focus()
        await page.keyboard.press("ArrowDown")

        await expect(page.get_by_role("radio", name="Red-green")).to_be_checked()
        await expect(page.locator("html")).to_have_attribute(
            "data-colours", "red-green"
        )


async def test_a_choice_that_is_not_saved_is_taken_back(
    tmp_path: Path, sock_path: Path, browser: Browser
) -> None:
    async with _chief(tmp_path, sock_path) as base:
        page = await _signed_in(browser, base)
        await _open_section(page)
        await page.route(
            "**/accessibility",
            lambda route: (
                route.fulfill(status=409, body="it was not saved: disk full")
                if route.request.method == "POST"
                else route.continue_()
            ),
        )

        await page.get_by_role("radio", name="Reduced").click()

        await expect(page.locator("#toast")).to_contain_text("disk full")
        await expect(
            page.get_by_role("radio", name="Same as my device")
        ).to_be_checked()
        await expect(page.locator("html")).to_have_attribute("data-motion", "device")


# the two places that put text in a status colour on a button that fills when hovered
FILLED = """
<button class="cbtn room" aria-expanded="false"><span class="meter low"><i></i></span>
  <span class="two"><span class="l1">5% left</span>
  <span class="l2">Shortens soon</span></span></button>
<button class="hp-sum"><span class="hp-word" data-state="needs_ok">Needs your OK</span>
  <span class="hp-word" data-state="failed">Failed</span></button>
"""
# each such text's colour and the fill it lies on, as #rrggbb
ON_FILL = """(button) => {
  const code = (rgb) => "#" + rgb.match(/[0-9]+/g).slice(0, 3)
    .map((v) => Number(v).toString(16).padStart(2, "0")).join("");
  const fill = code(getComputedStyle(button).backgroundColor);
  return [...button.querySelectorAll(".l1,.l2,.hp-word")].map((text) =>
    [text.textContent, code(getComputedStyle(text).color), fill]);
}"""


@pytest.mark.parametrize("theme", ["light", "dark"])
@pytest.mark.parametrize("colours", ["standard", "red-green", "blue-yellow", "none"])
async def test_status_text_can_be_read_on_a_filled_button(
    browser: Browser, colours: str, theme: str
) -> None:
    page = await (await browser.new_context(reduced_motion="reduce")).new_page()
    await page.set_content(
        f'<html data-colours="{colours}" data-theme="{theme}">'
        f"<style>{STYLES}</style>{FILLED}"
    )

    async def check(selector: str) -> None:
        for text, colour, fill in await page.locator(selector).evaluate(ON_FILL):
            assert contrast(colour, fill) >= TEXT_CONTRAST, (text, colour, fill)

    for selector in (".cbtn", ".hp-sum"):
        await page.hover(selector)
        await check(selector)
    await page.mouse.move(0, 600)
    await page.locator(".cbtn").evaluate("b => b.setAttribute('aria-expanded', true)")
    await check(".cbtn")


# a part of the bar and its dot in the list, as composer.js builds them
PARTS_DRAWN = """
<div class="parts"><div class="parts-bar"><span class="part" data-part="prompt"></span>
</div><ul class="parts-list"><li><span class="dot"></span></li></ul></div>
"""


async def test_with_no_colour_a_dark_part_is_drawn_with_its_rim(
    browser: Browser,
) -> None:
    page = await (await browser.new_context()).new_page()
    await page.set_content(
        '<html data-colours="none" data-theme="dark">'
        f"<style>{STYLES}</style>{PARTS_DRAWN}"
    )

    for selector in (".part", ".dot"):
        shadow = await page.locator(selector).evaluate(
            "e => getComputedStyle(e).boxShadow"
        )
        assert shadow == "rgb(118, 118, 118) 0px 0px 0px 1px inset", selector
