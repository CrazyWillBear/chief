"""Browser e2e for the sidebar's status mark (#495): a chat's turn in flight shows as
Working and clears when it ends, and a failed turn's error survives a reload. Through
Chromium against a real daemon. Opt-in: marked ``browser`` like the other e2e tests.
"""

import pytest
from playwright.async_api import Browser, expect

from chief.boot.app import App
from tests.boot.test_e2e_squads import _row, _seed, browser, live, provider, signed_in

__all__ = ["browser", "live", "provider"]  # fixtures

pytestmark = [pytest.mark.browser, pytest.mark.timeout(120)]


async def test_a_chat_holding_its_turn_shows_working_until_it_ends(
    live: tuple[App, str], browser: Browser
) -> None:
    app, base_url = live
    await _seed(app, "web:alpha")
    page = await signed_in(browser, base_url)
    alpha = _row(page, "alpha")
    session = await app.cleanup._manager.get_or_create("web:alpha", "web")
    await session.lock.acquire()
    await expect(alpha.locator(".status")).to_have_text("Working")
    session.lock.release()
    await expect(alpha.locator(".status")).to_be_hidden()


async def test_a_failed_turns_error_is_shown_after_a_reload(
    live: tuple[App, str], browser: Browser
) -> None:
    app, base_url = live
    await _seed(app, "web:alpha")
    await app.store.set_error("web:alpha", "error: proxy down")
    page = await signed_in(browser, base_url)
    alpha = _row(page, "alpha")
    await expect(alpha.locator(".status")).to_have_text("Error")
    await expect(alpha.locator(".status")).to_have_attribute(
        "title", "error: proxy down"
    )
