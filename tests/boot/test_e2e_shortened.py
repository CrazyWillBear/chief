"""Browser e2e for a shortened chat (#531): each shortened line opens to the summary
chief works from, and the older rows above the lines load a step at a time as the
page scrolls up. A shortening while the page is open leaves each message once.
Chromium against a real daemon; the store is seeded directly. Opt-in: marked
``browser`` like the other e2e tests."""

import pytest
from playwright.async_api import Browser, Page, expect

from chief.agent.compaction_keep import NOTE_PREFIX
from chief.boot.app import App
from tests.boot.test_e2e_squads import browser, live, provider, signed_in

__all__ = ["browser", "live", "provider"]  # fixtures

pytestmark = [pytest.mark.browser, pytest.mark.timeout(120)]


def talk(start: int, count: int) -> list[dict[str, str]]:
    """Alternating owner and chief messages, each named by its index."""
    return [
        {"role": "user" if i % 2 == 0 else "assistant", "content": f"m{i}"}
        for i in range(start, start + count)
    ]


def note(summary: str) -> dict[str, str]:
    return {"role": "system", "content": NOTE_PREFIX + summary}


async def _seed(app: App) -> None:
    """300 messages shortened, then 60 more shortened again: two lines in the chat."""
    await app.store.ensure_session("web:main", "web")
    await app.store.append("web:main", talk(0, 300))
    await app.store.shorten("web:main", [note("summary one"), *talk(260, 40)], 40)
    await app.store.append("web:main", talk(300, 60))
    await app.store.shorten("web:main", [note("summary two"), *talk(320, 40)], 40)


async def _older_step(page: Page) -> None:
    """Scroll to the top, where the next step of older rows loads."""
    before = await page.locator(".msg").count()
    await page.evaluate("document.getElementById('scroll').scrollTop = 0")
    await expect(page.locator(".msg")).not_to_have_count(before)


async def _load_to_the_top(page: Page, first: str) -> None:
    """Load steps until the oldest message, ``first``, is on the page."""
    for _ in range(6):
        if await page.get_by_text(first, exact=True).count():
            return
        await _older_step(page)
    raise AssertionError(f"{first} never loaded")


async def test_shortened_lines_open_to_their_summary_and_older_rows_load_as_you_scroll(
    live: tuple[App, str], browser: Browser
) -> None:
    app, base_url = live
    await _seed(app)
    page = await signed_in(browser, base_url)
    lines = page.locator(".shortened")
    await expect(lines).to_have_count(1)  # the newest line; the older one loads above
    await expect(page.get_by_text("summary two")).to_be_hidden()
    await lines.first.locator("summary").click()
    await expect(page.get_by_text("summary two")).to_be_visible()
    await expect(page.get_by_text("m0", exact=True)).to_have_count(0)

    await _older_step(page)  # 100 rows, which hold the older line
    await expect(lines).to_have_count(2)
    assert await page.evaluate("document.getElementById('scroll').scrollTop") > 0
    await expect(page.get_by_text("m0", exact=True)).to_have_count(0)

    await lines.nth(0).locator("summary").click()
    await expect(page.get_by_text("summary one")).to_be_visible()
    await _load_to_the_top(page, "m0")
    await expect(page.get_by_text("m0", exact=True)).to_have_count(1)
    await expect(page.get_by_text("m300", exact=True)).to_have_count(1)


async def test_a_shortening_while_the_page_is_open_leaves_each_message_once(
    live: tuple[App, str], browser: Browser
) -> None:
    app, base_url = live
    await _seed(app)
    page = await signed_in(browser, base_url)
    await expect(page.locator(".shortened")).to_have_count(1)

    await app.store.shorten("web:main", [note("summary three"), *talk(340, 20)], 20)
    await page.evaluate("resync(state.current)")  # what a finished turn triggers
    await expect(page.locator(".shortened")).to_have_count(1)
    await expect(page.get_by_text("m340", exact=True)).to_have_count(1)
    await expect(page.get_by_text("m320", exact=True)).to_have_count(0)

    await _load_to_the_top(page, "m0")
    for text in ["m0", "m200", "m300", "m339", "m340"]:
        await expect(page.get_by_text(text, exact=True)).to_have_count(1)
