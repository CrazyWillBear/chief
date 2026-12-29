"""Browser e2e for the squad page's group chat (#496): "@" completion, whom a message
will wake, marked names, live posts and who is working on an answer. Only the LLM is
stubbed. Opt-in: marked ``browser`` like the other e2e tests.
"""

import pytest
from playwright.async_api import Browser, Page, expect

from chief.boot.app import App
from tests.boot.test_e2e_squads import (
    _crew,
    _seed,
    _squad,
    _squads,
    browser,
    live,
    provider,
    signed_in,
)

__all__ = ["browser", "live", "provider"]  # fixtures

pytestmark = [pytest.mark.browser, pytest.mark.timeout(120)]

ALPHA, BETA, GAMMA = "web:alpha", "web:beta", "web:gamma ray"


async def _open_crew(app: App, page: Page) -> None:
    """Store crew, led by beta, with alpha and "gamma ray", and open its page."""
    await _seed(app, ALPHA, BETA, GAMMA)
    await _crew(app)
    [crew] = await _squads(app).all()
    await _squads(app).add_member(crew.id, GAMMA, made=False)
    await page.evaluate("void loadSessions()")
    await _squad(page, "crew").locator(".squad-name").click()
    await expect(page.locator("#sp-members li")).to_have_count(3)


async def test_the_squad_page_calls_its_posts_the_group_chat(
    live: tuple[App, str], browser: Browser
) -> None:
    app, base_url = live
    page = await signed_in(browser, base_url)
    await _open_crew(app, page)
    part = page.locator(".sp-part", has=page.locator("#sp-posts"))
    await expect(part.locator("h3")).to_have_text("Group chat")
