"""The Stop button in the message box, in a real browser against a live daemon. Only
the LLM is stubbed. Opt-in: marked ``browser`` like the other e2e tests."""

import asyncio
from pathlib import Path

import pytest
from playwright.async_api import Browser, ViewportSize, expect

from chief.agent.stoppable import STOPPED_TEXT
from tests.boot.browser import live_config, login, serving
from tests.boot.test_e2e_squads import browser
from tests.fakes import FakeProvider, text_turn

__all__ = ["browser"]  # fixture

pytestmark = [
    pytest.mark.browser,
    pytest.mark.timeout(120),
    pytest.mark.asyncio(loop_scope="module"),  # the loop its Chromium runs on
]

DESKTOP: ViewportSize = {"width": 1280, "height": 800}
PHONE: ViewportSize = {"width": 390, "height": 844}


@pytest.mark.parametrize("size", [DESKTOP, PHONE], ids=["desktop", "phone"])
async def test_the_stop_button_stops_a_working_chat(
    tmp_path: Path, sock_path: Path, browser: Browser, size: ViewportSize
) -> None:
    provider = FakeProvider([text_turn("next answered")])
    provider.gate = asyncio.Event()
    async with serving(live_config(tmp_path, sock_path), provider) as (_, base_url):
        page = await browser.new_page(viewport=size)
        await login(page, base_url)
        box = page.get_by_label("Message", exact=True)
        stop = page.get_by_role("button", name="Stop", exact=True)
        await expect(stop).to_be_hidden()

        await box.fill("go")
        await page.locator("#sendbtn").click()
        await expect(stop).to_be_visible()
        bounds = await stop.bounding_box()
        assert bounds and bounds["height"] >= 44
        assert bounds["x"] + bounds["width"] <= size["width"]

        if size is DESKTOP:  # by keyboard
            await stop.focus()
            await page.keyboard.press("Enter")
        else:
            await stop.click()

        await expect(page.locator("#log")).to_contain_text(STOPPED_TEXT)
        await expect(stop).to_be_hidden()

        provider.gate = None
        await box.fill("again")
        await page.locator("#sendbtn").click()
        await expect(page.locator("#log")).to_contain_text("next answered")

        # Typed, with nothing running: the answer shows under the command.
        await box.fill("/stop")
        await page.locator("#sendbtn").click()
        await expect(page.locator("#log")).to_contain_text("nothing is running here")
