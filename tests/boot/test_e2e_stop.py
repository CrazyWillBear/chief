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


async def test_a_double_click_on_stop_leaves_the_queued_turn_running(
    tmp_path: Path, sock_path: Path, browser: Browser
) -> None:
    provider = FakeProvider([text_turn("next answered")])
    provider.gate = asyncio.Event()
    async with serving(live_config(tmp_path, sock_path), provider) as (_, base_url):
        page = await browser.new_page(viewport=DESKTOP)
        await login(page, base_url)
        box = page.get_by_label("Message", exact=True)
        stop = page.get_by_role("button", name="Stop", exact=True)
        for text in ("go", "and then"):
            await box.fill(text)
            await page.locator("#sendbtn").click()
            await expect(stop).to_be_visible()
        await asyncio.wait_for(provider.entered.wait(), 10)

        await stop.click()
        await asyncio.sleep(0.15)  # the queued turn runs by now
        # Back at once, though the stopped turn's tick says nothing runs.
        await expect(stop).to_be_visible()
        await expect(page.locator("#working")).to_be_visible()
        await stop.click()
        await asyncio.sleep(0.5)
        provider.gate.set()

        await expect(page.locator("#log")).to_contain_text("next answered")
        await expect(page.get_by_text(STOPPED_TEXT)).to_have_count(1)


async def test_working_shows_for_a_shortening_and_ends_with_it(
    tmp_path: Path, sock_path: Path, browser: Browser
) -> None:
    provider = FakeProvider([text_turn(t) for t in ("one", "two", "the note")])
    settings = live_config(
        tmp_path,
        sock_path,
        compaction_windows={"test-model": 1_000_000},
        compaction_keep_recent=2,
    )
    async with serving(settings, provider) as (_, base_url):
        page = await browser.new_page(viewport=DESKTOP)
        await login(page, base_url)
        box = page.get_by_label("Message", exact=True)
        stop = page.get_by_role("button", name="Stop", exact=True)
        working = page.locator("#working")
        for text, reply in (("first", "one"), ("second", "two")):
            await box.fill(text)
            await page.locator("#sendbtn").click()
            await expect(page.locator("#log")).to_contain_text(reply)
            await expect(working).to_be_hidden()

        provider.gate = asyncio.Event()
        await page.click("#rbtn")
        for place in ("#rm", "#ask"):
            await page.locator(place).get_by_role("button", name="Shorten now").click()
        await expect(stop).to_be_visible()
        await expect(working).to_be_visible()
        await page.click("#rbtn")  # the room's details, open as it ends
        parts = page.locator("#rm").get_by_role("listitem")
        await expect(parts.first).to_be_visible()
        await expect(parts.filter(has_text="Earlier summary")).to_have_count(0)
        provider.gate.set()
        # Well within a heartbeat: the server says it ended, as no tick does.
        await expect(working).to_be_hidden()
        await expect(stop).to_be_hidden()
        await expect(parts.filter(has_text="Earlier summary")).to_be_visible()
        await expect(page.locator("#log .shortened")).to_be_visible()
