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


async def test_a_list_held_across_a_status_push_ends_on_the_newest_status(
    live: tuple[App, str], browser: Browser
) -> None:
    app, base_url = live
    await _seed(app, "web:alpha")
    page = await signed_in(browser, base_url)
    alpha = _row(page, "alpha")
    # The stream's open refetches the list before it says "Connected"; wait it out.
    await expect(page.locator("#conn-label")).to_have_text("Connected")
    await page.evaluate("sessionsLoad")
    fetched, release = asyncio.Event(), asyncio.Event()
    held: list[APIResponse] = []
    requests = 0

    async def stale_then_newer(route: Route) -> None:
        nonlocal requests
        requests += 1
        if not held:  # the first answer predates the error pushed below
            held.append(await route.fetch())
            fetched.set()
            await release.wait()
            await route.fulfill(response=held[0])
            return
        answer = await route.fetch()  # a later answer says what the server now knows
        rows = await answer.json()
        for row in rows:
            if row["thread"] == "web:alpha":
                row["status"], row["reason"] = "needs_you", ""
        await route.fulfill(response=answer, json=rows)

    await page.route("**/sessions", stale_then_newer)
    await page.evaluate("void loadSessions()")  # the chain waits on the held answer
    await fetched.wait()
    await page.evaluate("setStatus('web:alpha', {status: 'error', reason: 'x'})")
    await expect(alpha.locator(".status")).to_have_text("Error")
    release.set()
    await page.evaluate("sessionsLoad")
    assert requests == 2
    await expect(alpha.locator(".status")).to_have_text("Needs you")


async def test_a_failed_read_keeps_the_sidebar(
    live: tuple[App, str], browser: Browser
) -> None:
    app, base_url = live
    await _seed(app, "web:alpha")
    page = await signed_in(browser, base_url)
    await expect(page.locator("#conn-label")).to_have_text("Connected")
    await page.evaluate("sessionsLoad")
    await page.evaluate("setStatus('web:alpha', {status: 'error', reason: 'x'})")
    await page.route("**/sessions", lambda route: route.fulfill(status=500))
    await page.evaluate("loadSessions()")  # rejects if the read's null is not handled
    alpha = _row(page, "alpha")
    await expect(alpha.locator(".status")).to_have_text("Error")
    await expect(_row(page, "Main")).to_be_visible()
