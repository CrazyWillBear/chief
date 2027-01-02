"""The Accessibility settings, in real browsers against a live daemon."""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path

import pytest
from playwright.async_api import Browser, Page, expect

from tests.boot.browser import PASSWORD, live_config, login, open_settings, serving
from tests.boot.test_e2e_squads import browser
from tests.fakes import FakeProvider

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


async def _signed_in(browser: Browser, base: str) -> Page:
    """A browser of its own, with its own cookies and storage: a second device."""
    page = await (await browser.new_context()).new_page()
    await login(page, base)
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
        await second.wait_for_function("typeof loadSessions === 'function'")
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
