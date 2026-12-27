"""Browser e2e for squads in the sidebar (#442): drags, the take-out zone, the row
menu and the dialogs, through Chromium against a real daemon. Only the LLM is
stubbed. Opt-in: marked ``browser`` like the cockpit tests.
"""

from collections.abc import AsyncIterator
from pathlib import Path

import pytest
from playwright.async_api import Locator, Page, async_playwright, expect

from chief.boot.app import App, build_app
from chief.config import Config
from chief.persistence.squads import SquadStore
from tests.boot.browser import PASSWORD, free_port, login, wait_served
from tests.fakes import FakeProvider

pytestmark = [pytest.mark.browser, pytest.mark.timeout(120)]


@pytest.fixture
async def live(tmp_path: Path, sock_path: Path) -> AsyncIterator[tuple[App, str]]:
    """A live daemon serving the web UI on localhost. Yields (app, base_url)."""
    port = free_port()
    config = Config(
        models={"default": "test-model"},
        db_path=tmp_path / "chief.db",
        socket_path=sock_path,
        web_password=PASSWORD,
        web_host="127.0.0.1",
        web_port=port,
    )
    app = await build_app(config, provider=FakeProvider([]))
    await app.start()
    base_url = f"http://127.0.0.1:{port}"
    await wait_served(base_url)
    try:
        yield app, base_url
    finally:
        await app.stop()


def _row(page: Page, title: str) -> Locator:
    return page.locator("#buflist li", has_text=title).first


async def test_dragging_a_chat_onto_another_makes_a_squad_led_by_the_one_dropped_on(
    live: tuple[App, str],
) -> None:
    app, base_url = live
    await app.store.ensure_session("web:alpha", "web")
    await app.store.ensure_session("web:beta", "web")
    async with async_playwright() as pw:
        browser = await pw.chromium.launch()
        page = await browser.new_page()
        await login(page, base_url)
        await _row(page, "alpha").drag_to(_row(page, "beta"))

        header = page.locator("#buflist li.squad")
        await expect(header).to_have_count(1)
        [squad] = await SquadStore(app.store._factory).all()
        assert (squad.leader, list(squad.members)) == ("web:beta", ["web:alpha"])
        await expect(header).to_contain_text(squad.name)
        await browser.close()
