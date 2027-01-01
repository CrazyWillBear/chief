"""Browser e2e for a shortened chat (#531): each shortened line opens to the summary
chief works from, and the older rows above the lines load a step at a time as the
page scrolls up. A shortening while the page is open leaves each message once.
Chromium against a real daemon; the store is seeded directly. Opt-in: marked
``browser`` like the other e2e tests."""

import pytest
from playwright.async_api import Browser, Page, Route, expect

from chief.boot.app import App
from chief.provider.base import NOTE_PREFIX
from tests.boot.test_e2e_squads import browser, live, provider, signed_in

__all__ = ["browser", "live", "provider"]  # fixtures

pytestmark = [
    pytest.mark.browser,
    pytest.mark.timeout(120),
    pytest.mark.asyncio(loop_scope="module"),  # the loop its Chromium runs on
]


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
    # In one go: a step already on its way (a click that scrolls near the top asks for
    # one) would otherwise land between the two, and pass for the step of this scroll.
    before = await page.evaluate("""() => {
        const count = document.querySelectorAll('.msg').length;
        document.getElementById('scroll').scrollTop = 0;
        return count;
    }""")
    await expect(page.locator(".msg")).not_to_have_count(before)


async def _scroll_to(page: Page, text: str) -> None:
    """Put the message ``text`` at the top of the view, which unpins the page. Waits for
    the frame, so the scroll has reached the page's ``pinned`` flag."""
    await page.evaluate(
        """async (text) => {
            const scroller = document.getElementById('scroll');
            const body = [...document.querySelectorAll('.msg .body')]
                .find((b) => b.textContent.trim() === text);
            scroller.scrollTop += body.closest('.msg').getBoundingClientRect().top
                - scroller.getBoundingClientRect().top;
            await new Promise((done) => requestAnimationFrame(() => done()));
        }""",
        text,
    )


async def _top_of(page: Page, text: str) -> float:
    """Where the message ``text`` sits, in pixels from the top of the view."""
    return float(
        await page.evaluate(
            """(text) => {
                const body = [...document.querySelectorAll('.msg .body')]
                    .find((b) => b.textContent.trim() === text);
                return body.closest('.msg').getBoundingClientRect().top
                    - document.getElementById('scroll').getBoundingClientRect().top;
            }""",
            text,
        )
    )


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
    await expect(page.locator(".shortened")).to_have_count(2)  # summary two loads above
    await expect(page.get_by_text("m320", exact=True)).to_have_count(1)
    await expect(page.get_by_text("m340", exact=True)).to_have_count(1)

    await _load_to_the_top(page, "m0")
    for text in ["m0", "m200", "m300", "m339", "m340"]:
        await expect(page.get_by_text(text, exact=True)).to_have_count(1)


async def test_a_shortening_while_scrolled_up_keeps_the_view_and_appends_its_folds(
    live: tuple[App, str], browser: Browser
) -> None:
    app, base_url = live
    await _seed(app)
    page = await signed_in(browser, base_url)
    await expect(page.get_by_text("m340", exact=True)).to_have_count(1)  # history shown
    await _older_step(page)  # loads note one's line too
    await expect(page.locator(".shortened")).to_have_count(2)
    await _scroll_to(page, "m330")  # m330 is about to be folded
    assert await page.evaluate("pinned") is False
    before = await _top_of(page, "m330")

    await app.store.shorten("web:main", [note("summary three"), *talk(340, 20)], 20)
    await page.evaluate("resync(state.current)")
    assert abs(await _top_of(page, "m330") - before) <= 2
    await expect(page.get_by_text("m320", exact=True)).to_have_count(1)
    await expect(page.get_by_text("m330", exact=True)).to_have_count(1)
    await expect(page.locator(".shortened")).to_have_count(3)  # one, two, three


async def test_a_failed_fetch_of_the_folded_rows_keeps_the_view_until_a_later_resync(
    live: tuple[App, str], browser: Browser
) -> None:
    app, base_url = live
    await _seed(app)
    page = await signed_in(browser, base_url)
    await expect(page.get_by_text("m340", exact=True)).to_have_count(1)
    await _older_step(page)
    await expect(page.locator(".shortened")).to_have_count(2)
    await _scroll_to(page, "m330")
    before = await _top_of(page, "m330")

    async def fail(route: Route) -> None:
        await route.fulfill(status=500)

    await page.route("**/history/older*", fail)
    await app.store.shorten("web:main", [note("summary three"), *talk(340, 20)], 20)
    await page.evaluate("resync(state.current)")
    assert abs(await _top_of(page, "m330") - before) <= 2
    await expect(page.locator(".shortened")).to_have_count(2)
    await expect(page.locator("#toast")).to_be_visible()

    await page.unroute("**/history/older*")
    await page.evaluate("resync(state.current)")
    await expect(page.locator(".shortened")).to_have_count(3)
    await expect(page.get_by_text("m330", exact=True)).to_have_count(1)


async def test_a_shortening_keeps_the_view_on_the_first_kept_message(
    live: tuple[App, str], browser: Browser
) -> None:
    app, base_url = live
    await _seed(app)
    page = await signed_in(browser, base_url)
    await expect(page.get_by_text("m340", exact=True)).to_have_count(1)
    await _scroll_to(page, "m340")  # the first kept message; a new line lands above
    assert await page.evaluate("pinned") is False
    before = await _top_of(page, "m340")

    await app.store.shorten("web:main", [note("summary three"), *talk(340, 20)], 20)
    await page.evaluate("resync(state.current)")
    assert abs(await _top_of(page, "m340") - before) <= 2
    await expect(page.get_by_text("m340", exact=True)).to_have_count(1)
    await expect(page.locator(".shortened")).to_have_count(2)  # two, then three


async def test_the_first_shortening_while_open_keeps_the_view_and_loads_what_it_folds(
    live: tuple[App, str], browser: Browser
) -> None:
    app, base_url = live
    await app.store.ensure_session("web:main", "web")
    await app.store.append("web:main", talk(0, 300))
    page = await signed_in(browser, base_url)
    await expect(page.get_by_text("m299", exact=True)).to_have_count(1)
    await _scroll_to(page, "m150")
    before = await _top_of(page, "m150")

    await app.store.shorten("web:main", [note("summary one"), *talk(260, 40)], 40)
    await page.evaluate("resync(state.current)")
    assert abs(await _top_of(page, "m150") - before) <= 2
    await expect(page.get_by_text("m0", exact=True)).to_have_count(1)
    await expect(page.get_by_text("m259", exact=True)).to_have_count(1)
    await expect(page.locator(".shortened")).to_have_count(1)


async def test_a_failed_older_step_offers_a_retry_that_loads_it(
    live: tuple[App, str], browser: Browser
) -> None:
    app, base_url = live
    await _seed(app)
    page = await signed_in(browser, base_url)
    await expect(page.locator(".shortened")).to_have_count(1)

    async def fail(route: Route) -> None:
        await route.fulfill(status=500)

    await page.route("**/history/older*", fail)
    await page.evaluate("document.getElementById('scroll').scrollTop = 0")
    await expect(page.locator("#older .retry")).to_be_visible()
    await expect(page.locator(".shortened")).to_have_count(1)

    await page.unroute("**/history/older*")
    await page.locator("#older .retry").click()
    await expect(page.locator(".shortened")).to_have_count(2)
    await expect(page.locator("#older .retry")).to_have_count(0)


async def test_older_rows_load_when_the_chat_comes_back_from_the_squad_page(
    live: tuple[App, str], browser: Browser
) -> None:
    app, base_url = live
    await app.store.ensure_session("web:main", "web")
    await app.store.append("web:main", talk(0, 300))
    await app.store.shorten("web:main", [note("summary one"), *talk(298, 2)], 2)
    page = await signed_in(browser, base_url)
    await expect(page.get_by_text("m299", exact=True)).to_have_count(1)

    # a squad's group chat hides the chat: its scroller has no height, so nothing loads
    await page.evaluate(
        "el('pane').classList.add('on-group'); openThread(state.current)"
    )
    await expect(page.locator(".shortened")).to_have_count(1)
    await expect(page.get_by_text("m297", exact=True)).to_have_count(0)

    await page.evaluate("state.page = 'x'; state.group = true; switchTo(state.current)")
    await expect(page.get_by_text("m297", exact=True)).to_have_count(1)


async def test_the_line_sentence_wraps_on_a_narrow_screen(
    live: tuple[App, str], browser: Browser
) -> None:
    app, base_url = live
    await _seed(app)
    page = await signed_in(browser, base_url)
    await expect(page.locator(".shortened")).to_have_count(1)
    await page.set_viewport_size({"width": 320, "height": 700})
    # The page takes a frame to lay itself out at the new width.
    label = await page.locator(".shortened .label").first.element_handle()
    await page.wait_for_function("e => e.scrollWidth <= e.clientWidth", arg=label)
