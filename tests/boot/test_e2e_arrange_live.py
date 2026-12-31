"""A live update that arrives in the middle of a pointer drag in the sidebar (#628):
the rows hold still under it, and the drop answers to how things are by then. Opt-in:
marked ``browser``."""

import pytest
from playwright.async_api import Browser, expect

from chief.boot.app import App
from tests.boot.browser import hold_over
from tests.boot.test_e2e_arrange import _chat, _members, _open, _ready, _shows
from tests.boot.test_e2e_squads import browser, live, provider
from tests.fakes import FakeProvider, text_turn

__all__ = ["browser", "live", "provider"]  # fixtures

pytestmark = [
    pytest.mark.browser,
    pytest.mark.timeout(120),
    pytest.mark.asyncio(loop_scope="module"),  # the loop its Chromium runs on
]


async def test_a_reply_during_a_drag_holds_the_rows_still_and_the_drop_still_lands(
    live: tuple[App, str], browser: Browser, provider: FakeProvider
) -> None:
    app, base_url = live
    provider.route("PING", [text_turn("ok")])
    page = await _open(app, browser, base_url)
    await page.get_by_text("Latest message").click()
    await hold_over(page, _chat(page, "a"), _chat(page, "c"), 0.5)
    await expect(_chat(page, "c")).to_have_attribute("data-drop", "ready")

    sent = await page.request.post(
        f"{base_url}/send", data={"thread": "web:b", "text": "PING"}
    )
    assert sent.ok
    await page.wait_for_function("() => state.sessions[0].thread === 'web:b'")
    await _shows(page, "main", "d", "c", "b", "a")  # still

    await page.mouse.up()
    await expect(page.locator("#toast")).to_contain_text("a joined squad-1.")
    assert await _members(app) == {"web:c": ["web:a"]}
    await _shows(page, "b", "main", "d", "#squad-1", "c", "a")


async def test_a_chat_deleted_during_a_drag_onto_it_is_not_made_anew(
    live: tuple[App, str], browser: Browser
) -> None:
    app, base_url = live
    page = await _open(app, browser, base_url)
    await _ready(page)
    await hold_over(page, _chat(page, "a"), _chat(page, "c"), 0.5)
    await expect(_chat(page, "c")).to_have_attribute("data-drop", "ready")

    gone = await page.request.post(f"{base_url}/delete", data={"thread": "web:c"})
    assert gone.ok
    await page.wait_for_function(
        "() => !state.sessions.some((s) => s.thread === 'web:c')"
    )
    posts: list[str] = []
    page.on("request", lambda r: posts.append(r.url) if r.method == "POST" else None)
    await page.mouse.up()
    await expect(page.locator("#toast")).to_contain_text("c is gone")
    await _shows(page, "main", "d", "b", "a")
    assert posts == []
    assert "web:c" not in await app.store.channels()
    assert await _members(app) == {}
