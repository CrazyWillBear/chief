"""Browser e2e for ``text_owner`` in the cockpit (#467): a text the owner got shows as
a chief message where its tool step stood, and a reload shows the same rows.

Set ``CHIEF_E2E_SHOTS`` to a directory to keep the desktop and phone screenshots.
Opt-in: marked ``browser`` like the other e2e tests.
"""

import os
from pathlib import Path

import pytest
from playwright.async_api import Browser, Locator, expect

from chief.adapters.base import Message
from tests.boot.browser import live_config, serving, wait_for
from tests.boot.test_e2e_sidebar import _settled
from tests.boot.test_e2e_squads import browser, signed_in
from tests.fakes import CapturingAdapter, FakeProvider, text_turn, tool_turn

__all__ = ["browser"]  # fixture

pytestmark = [
    pytest.mark.browser,
    pytest.mark.timeout(120),
    pytest.mark.asyncio(loop_scope="module"),  # the loop its Chromium runs on
]

OWNER = "+15550000001"  # the owner's own iMessage thread


async def _rows(log: Locator) -> list[str]:
    rows: list[str] = await log.evaluate(
        "el => [...el.children].map(c => c.className + ' | ' + c.textContent)"
    )
    return rows


async def test_a_text_the_owner_got_reads_the_same_live_and_after_a_reload(
    tmp_path: Path, sock_path: Path, browser: Browser
) -> None:
    provider = FakeProvider(
        [
            tool_turn("text_owner", {"text": "on it"}, "t1"),
            tool_turn("read_file", {"path": "README.md"}, "r1"),
            tool_turn("text_owner", {"text": "<b>bold</b> *done*"}, "t2"),
            text_turn("told them"),
        ]
    )
    config = live_config(tmp_path, sock_path, imessage_owner_handles=(OWNER,))
    async with serving(config, provider) as (app, base_url):
        device = CapturingAdapter("imessage")
        app.dispatcher.register(device)
        await app.store.ensure_session(OWNER, "imessage")
        page = await signed_in(browser, base_url)
        await _settled(page)
        await page.locator("#buflist li", has_text=OWNER).first.click()
        await wait_for(lambda: app.hub.is_watched(OWNER))

        await app.dispatcher.handle(
            Message(channel="imessage", sender="system", thread_key=OWNER, text="wake")
        )
        log = page.locator("#log")
        await expect(log.locator(".msg.chief", has_text="told them")).to_be_visible()
        assert device.sent == [(OWNER, "on it"), (OWNER, "<b>bold</b> *done*")]

        # Both texts are chief rows, the read between them is the only step, and
        # the text is words, not markup.
        await expect(log.locator(".msg.chief", has_text="on it")).to_be_visible()
        await expect(log.locator(".step")).to_have_count(1)
        await expect(log.locator(".step")).to_contain_text("Read a file")
        await expect(log.locator(".msg.chief .body b")).to_have_count(0)
        await expect(log.locator(".msg.chief", has_text="<b>bold</b>")).to_be_visible()
        live = await _rows(log)

        shots = os.environ.get("CHIEF_E2E_SHOTS")
        if shots:
            await page.mouse.move(700, 400)
            await page.screenshot(path=f"{shots}/text-owner-desktop.png")
            await page.set_viewport_size({"width": 390, "height": 844})
            await expect(page.locator("#buffers")).to_be_hidden()  # slide-out ends
            await page.screenshot(path=f"{shots}/text-owner-phone.png")
            await page.set_viewport_size({"width": 1280, "height": 800})

        await page.reload()
        await _settled(page)
        await page.locator("#buflist li", has_text=OWNER).first.click()
        await expect(log.locator(".msg.chief", has_text="told them")).to_be_visible()
        assert await _rows(log) == live
