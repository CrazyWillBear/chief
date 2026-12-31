"""Browser e2e for an approval card across a dropped live connection (#274).

A card is open in the chat; the page's live stream is cut and restored. The card
must still be there once and still answerable. A card answered elsewhere while
the page was offline must be gone after the reconnect. Chromium against a real
daemon; only the LLM is stubbed. Opt-in: marked ``browser`` like the cockpit tests.
"""

from pathlib import Path

import pytest
from playwright.async_api import Browser, Page, expect

from chief.boot.app import App
from tests.boot.test_e2e_squads import browser, live, provider, signed_in
from tests.fakes import FakeProvider, text_turn, tool_turn

__all__ = ["browser", "live", "provider"]  # fixtures

pytestmark = [
    pytest.mark.browser,
    pytest.mark.timeout(120),
    pytest.mark.asyncio(loop_scope="module"),  # the loop its Chromium runs on
]

CARD_ID = 1  # the first card a fresh daemon opens


async def _card_open(page: Page, provider: FakeProvider, folder: Path) -> None:
    """Ask the main chat for a write, which waits on the owner's card."""
    path = str(folder / "note.txt")
    write = tool_turn("write_file", {"path": path, "content": "hi"})
    provider.route("CARD274", [write, text_turn("ok")])
    await page.fill("#input", "CARD274")
    await page.press("#input", "Enter")
    await expect(page.locator(".approval")).to_have_count(1)


async def _cut(app: App, page: Page) -> None:
    """End every open stream on the server, as a dropped connection would."""
    app.hub.close()
    await expect(page.locator("#conn")).to_have_class("down")


async def test_a_card_survives_a_dropped_connection_and_is_still_answerable(
    live: tuple[App, str], browser: Browser, provider: FakeProvider, tmp_path: Path
) -> None:
    app, base_url = live
    page = await signed_in(browser, base_url)
    await _card_open(page, provider, tmp_path)

    await _cut(app, page)
    await expect(page.locator("#conn")).to_have_class("live")  # browser reconnects

    await expect(page.locator(".approval")).to_have_count(1)
    allow = page.locator(".approval").get_by_role("button", name="Allow", exact=True)
    await allow.click()
    await expect(page.locator(".approval")).to_have_count(0)
    await expect(page.locator(".msg.chief", has_text="ok")).to_be_visible()


async def test_a_card_answered_elsewhere_while_offline_is_gone_after_reconnect(
    live: tuple[App, str], browser: Browser, provider: FakeProvider, tmp_path: Path
) -> None:
    app, base_url = live
    page = await signed_in(browser, base_url)
    await _card_open(page, provider, tmp_path)

    await _cut(app, page)
    await page.context.set_offline(True)  # the reconnect attempts fail for now
    other = await signed_in(browser, base_url)  # its own cookies, so it is online
    answered = await other.request.post(
        f"{base_url}/approve", data={"id": CARD_ID, "answer": "yes"}
    )
    assert answered.status == 200

    await page.context.set_offline(False)
    await expect(page.locator("#conn")).to_have_class("live")
    await expect(page.locator(".approval")).to_have_count(0)
