"""Browser e2e for the sidebar's rows (#494): which chats can be deleted, one line per
chat, the row buttons, folded squads and the touch menu, through Chromium against a real
daemon. Only the LLM is stubbed. Opt-in: marked ``browser`` like the cockpit tests.
"""

import re

import pytest
from playwright.async_api import Browser, Page, expect

from chief.boot.app import App
from tests.boot.test_e2e_squads import (
    _crew,
    _open_menu,
    _row,
    _seed,
    _squad,
    browser,
    live,
    provider,
    signed_in,
)
from tests.fakes import FakeProvider, text_turn

__all__ = ["browser", "live", "provider"]  # fixtures

pytestmark = [pytest.mark.browser, pytest.mark.timeout(120)]

PEER = "+15551234567"
SHIELDED = re.compile(r"\bshielded\b")
UNREAD = re.compile(r"\bunread\b")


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


async def _reply_in(page: Page, base_url: str, thread: str, text: str) -> None:
    """Send the owner's text to a chat that is not on screen, for its routed reply."""
    sent = await page.request.post(
        f"{base_url}/send", data={"thread": thread, "text": text}
    )
    assert sent.ok


async def test_a_chat_is_one_line_with_an_icon_for_its_channel(
    live: tuple[App, str], browser: Browser, provider: FakeProvider
) -> None:
    app, base_url = live
    await _seed(app, "web:alpha", "web:kept")
    await app.store.set_shielded("web:kept", True)
    await app.store.ensure_session(PEER, "imessage")
    await app.store.ensure_session("cli:home", "cli")
    provider.route("PING", [text_turn("the answer")])
    page = await signed_in(browser, base_url)
    await _settled(page)

    for title, channel in ((PEER, "iMessage"), ("cli:home", "Terminal")):
        row = _row(page, title)
        await expect(row.locator(".chan svg")).to_be_visible()
        await expect(row.locator(".sr")).to_contain_text(channel)
    alpha = _row(page, "alpha")
    await expect(alpha.locator(".chan")).to_be_empty()

    await _reply_in(page, base_url, "web:alpha", "PING")
    await expect(alpha).to_have_class(UNREAD)
    await expect(alpha).not_to_contain_text("the answer")
    await expect(_row(page, "kept")).to_have_class(SHIELDED)
    heights = await page.locator("#buflist .open").evaluate_all(
        "(rows) => rows.map((row) => row.getBoundingClientRect().height)"
    )
    assert len(heights) == 5 and max(heights) - min(heights) < 0.5


async def test_a_squads_buttons_show_on_hover_or_focus_and_lean_to_the_cursor(
    live: tuple[App, str], browser: Browser
) -> None:
    app, base_url = live
    await _seed(app, "web:alpha", "web:beta")
    await _crew(app)
    page = await signed_in(browser, base_url)
    header = _squad(page, "crew")
    add, kill = header.locator(".add"), header.locator(".kill")
    await expect(add).to_have_css("opacity", "0")
    await expect(kill).to_have_css("opacity", "0")

    await header.locator(".squad-name").hover()
    await expect(add).to_have_css("opacity", "0.75")
    await expect(kill).to_have_css("opacity", "0.75")
    await add.hover(position={"x": 3, "y": 12})
    assert await add.evaluate("(b) => parseFloat(b.style.getPropertyValue('--x'))") < 0

    await page.mouse.move(700, 300)
    await expect(add).to_have_css("opacity", "0")
    await page.keyboard.press("Tab")  # so focus counts as the keyboard's
    await header.locator(".squad-name").focus()
    await expect(add).to_have_css("opacity", "0.75")

    buttons = page.locator("#buflist .rowbtn")
    assert await buttons.count() > 0
    assert await buttons.evaluate_all(
        "(all) => all.every((b) => b.classList.contains('magnet'))"
    )
