"""The settings page's classifiers tab, in a real browser against a live daemon."""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path

import pytest
import yaml
from playwright.async_api import Browser, Page, ViewportSize, expect

from chief.boot.app import App
from chief.home import code_dir
from chief.instance_seed import seed_instance
from tests.boot.browser import live_config, login, serving
from tests.boot.test_e2e_squads import browser
from tests.fakes import FakeProvider

__all__ = ["browser"]  # fixture

pytestmark = [
    pytest.mark.browser,
    pytest.mark.timeout(120),
    pytest.mark.asyncio(loop_scope="module"),  # the loop its Chromium runs on
]

DESKTOP: ViewportSize = {"width": 1280, "height": 900}
KEY = "sk-e2e-typesafe-key"
SHIPPED = ["Injection screen", "Auto mode checks", "Watch conditions"]


@asynccontextmanager
async def _classifiers(
    tmp_path: Path,
    sock_path: Path,
    browser: Browser,
    size: ViewportSize = DESKTOP,
    key: str = "",
) -> AsyncIterator[tuple[App, Page]]:
    """A daemon whose instance is the test folder, with the classifiers tab open.

    The instance has core's classifiers and the auto-tool-approval package's, and its
    config.yaml names the models the daemon was started with.
    """
    home = Path.cwd()
    seed_instance(code_dir(), home, ["auto-tool-approval"])
    (home / "data").mkdir(exist_ok=True)
    (home / "data" / "installed.yaml").write_text(
        yaml.safe_dump({"auto-tool-approval": {"source": "bundled"}})
    )
    (home / "config.yaml").write_text(
        yaml.safe_dump({"models": {"default": "test-model"}})
    )
    config = live_config(tmp_path, sock_path, typesafe_api_key=key)
    async with serving(config, FakeProvider([])) as (app, base):
        page = await browser.new_page(viewport=size)
        await login(page, base)
        await page.click("#settings-open")
        await page.click("#st-tab-classifiers")
        yield app, page
        await page.close()


async def test_the_tab_lists_each_classifier_with_its_facts(
    tmp_path: Path, sock_path: Path, browser: Browser
) -> None:
    async with _classifiers(tmp_path, sock_path, browser) as (_, page):
        rows = page.locator("#cl-list > li")
        await expect(rows).to_have_count(len(SHIPPED))
        for row, title in zip(await rows.all(), SHIPPED, strict=True):
            await expect(row.locator("summary")).to_contain_text(title)
        await expect(page.locator("#cl-judge")).to_be_visible()
        await expect(page.locator("#cl-key")).to_have_text("Jev key: none")


async def test_the_key_shows_as_in_place_and_its_value_never_does(
    tmp_path: Path, sock_path: Path, browser: Browser
) -> None:
    async with _classifiers(tmp_path, sock_path, browser, key=KEY) as (_, page):
        await expect(page.locator("#cl-key")).to_have_text("Jev key: in place")
        assert KEY not in await page.content()
