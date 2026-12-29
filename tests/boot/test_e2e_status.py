"""Browser e2e for the sidebar's status mark (#495): a chat's turn in flight shows as
Working and clears when it ends, and a failed turn's error survives a reload. Through
Chromium against a real daemon. Opt-in: marked ``browser`` like the other e2e tests.
"""

import asyncio

import pytest
from playwright.async_api import APIResponse, Browser, Route, expect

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


async def test_a_stale_list_does_not_overwrite_a_newer_status(
    live: tuple[App, str], browser: Browser
) -> None:
    app, base_url = live
    await _seed(app, "web:alpha")
    page = await signed_in(browser, base_url)
    alpha = _row(page, "alpha")
    fetched, release = asyncio.Event(), asyncio.Event()
    held: list[APIResponse] = []

    async def stale_then_newer(route: Route) -> None:
        # The first answer predates the status pushed below; the next one, asked
        # for because the page noticed, says what the server now knows.
        if held:
            answer = await route.fetch()
            rows = await answer.json()
            for row in rows:
                if row["thread"] == "web:alpha":
                    row["status"], row["reason"] = "needs_you", ""
            await route.fulfill(response=answer, json=rows)
            return
        held.append(await route.fetch())
        fetched.set()
        await release.wait()
        await route.fulfill(response=held[0])

    await page.route("**/sessions", stale_then_newer)
    await page.evaluate("void loadSessions()")  # the promise waits on the held answer
    await fetched.wait()
    await page.evaluate("setStatus('web:alpha', {status: 'working', reason: ''})")
    await expect(alpha.locator(".status")).to_have_text("Working")
    release.set()
    await page.evaluate("sessionsLoad")  # the stale answer applies, or is refetched
    await expect(alpha.locator(".status")).to_have_text("Needs you")
