"""Browser e2e for the sidebar's rows (#494): which chats can be deleted, one line per
chat, the row buttons, folded squads and the touch menu, through Chromium against a real
daemon. Only the LLM is stubbed. Opt-in: marked ``browser`` like the cockpit tests.
"""

import re

import pytest
from playwright.async_api import Browser, Page, expect

from chief.boot.app import App
from tests.boot.test_e2e_squads import (
    _open_menu,
    _row,
    _seed,
    browser,
    live,
    provider,
    signed_in,
)

__all__ = ["browser", "live", "provider"]  # fixtures

pytestmark = [pytest.mark.browser, pytest.mark.timeout(120)]

PEER = "+15551234567"
SHIELDED = re.compile(r"\bshielded\b")


async def _settled(page: Page) -> None:
    """Wait for the page's stream, and for the read of its chats that follows."""
    await expect(page.locator("#conn-label")).to_have_text("Connected")
    await page.evaluate("() => loadSessions()")


async def test_a_guarded_chat_has_no_delete_until_it_is_unguarded(
    live: tuple[App, str], browser: Browser
) -> None:
    app, base_url = live
    await _seed(app, "web:alpha")
    await app.store.set_shielded("web:alpha", True)
    page = await signed_in(browser, base_url)
    alpha = _row(page, "alpha")
    await expect(alpha).to_have_class(SHIELDED)
    await expect(alpha.locator(".kill")).to_be_hidden()

    menu = await _open_menu(page, "alpha")
    await menu.get_by_role("button", name="Unguard").click()
    await alpha.locator(".kill").click()
    await page.locator("#ask").get_by_role("button", name="Delete").click()
    await expect(alpha).to_have_count(0)
    assert await app.store.channel("web:alpha") is None


async def test_a_stale_page_cannot_delete_a_guarded_chat(
    live: tuple[App, str], browser: Browser
) -> None:
    app, base_url = live
    await _seed(app, "web:alpha")
    page = await signed_in(browser, base_url)
    await _settled(page)
    await app.store.set_shielded("web:alpha", True)  # below the manager: no frame

    alpha = _row(page, "alpha")
    await alpha.locator(".kill").click()
    await page.locator("#ask").get_by_role("button", name="Delete").click()
    await expect(page.locator("#toast")).to_contain_text("unguard it first")
    await expect(alpha.locator(".kill")).to_be_hidden()  # the page caught up
    await expect(alpha).to_have_class(SHIELDED)
    assert await app.store.channel("web:alpha") == "web"


async def test_deleting_an_imessage_chat_warns_that_it_can_come_back(
    live: tuple[App, str], browser: Browser
) -> None:
    app, base_url = live
    await app.store.ensure_session(PEER, "imessage")
    page = await signed_in(browser, base_url)
    row = page.locator(f'#buflist li[data-thread="{PEER}"]')
    await row.locator(".kill").click()
    ask = page.locator("#ask")
    await expect(ask).to_contain_text("comes back empty")
    await ask.get_by_role("button", name="Cancel").click()
    await expect(ask).to_be_hidden()
    assert await app.store.channel(PEER) == "imessage"

    await row.locator(".kill").click()
    await ask.get_by_role("button", name="Delete").click()
    await expect(row).to_have_count(0)
    assert await app.store.channel(PEER) is None


async def test_a_terminal_chat_is_deleted_with_its_x(
    live: tuple[App, str], browser: Browser
) -> None:
    app, base_url = live
    await app.store.ensure_session("cli:home", "cli")
    page = await signed_in(browser, base_url)
    row = page.locator('#buflist li[data-thread="cli:home"]')
    await row.locator(".kill").click()
    ask = page.locator("#ask")
    await expect(ask).to_be_visible()
    await expect(ask).not_to_contain_text("comes back empty")
    await ask.get_by_role("button", name="Delete").click()
    await expect(row).to_have_count(0)
    assert await app.store.channel("cli:home") is None
