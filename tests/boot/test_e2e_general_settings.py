"""The settings page's General tab, in a real browser against a live daemon."""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path

import httpx
import pytest
from playwright.async_api import Browser, Page, ViewportSize, expect

from chief.agent.manager import SessionManager
from chief.config import AliasSpec, BackendSpec, load_config
from tests.boot.browser import live_config, login, serving
from tests.boot.test_e2e_permission_groups import DESKTOP, SPILLING
from tests.boot.test_e2e_squads import browser
from tests.boot.test_settings_panel import PHONE
from tests.fakes import FakeProvider

__all__ = ["browser"]  # fixture

pytestmark = [
    pytest.mark.browser,
    pytest.mark.timeout(120),
    pytest.mark.asyncio(loop_scope="module"),  # the loop its Chromium runs on
]


@asynccontextmanager
async def _general(
    tmp_path: Path, sock_path: Path, browser: Browser, size: ViewportSize = DESKTOP
) -> AsyncIterator[tuple[SessionManager, Page]]:
    """A daemon with three chats, one on ``haiku``, and its General tab."""
    config = live_config(
        tmp_path,
        sock_path,
        provider_backends={"proxy": BackendSpec("http://127.0.0.1:9", "")},
        provider_aliases={
            "haiku": AliasSpec("proxy", "h", effort="low"),
            "plain": AliasSpec("proxy", "p", effort="off"),
        },
    )
    async with serving(config, FakeProvider([])) as (app, base):
        await app.store.ensure_session("web:Research", "web")
        manager = app.dispatcher._manager
        await manager.set_model("web:Errands", "web", "haiku")
        async with httpx.AsyncClient() as stranger:
            assert (await stranger.get(f"{base}/general")).status_code == 401
        page = await browser.new_page(viewport=size)
        await login(page, base)
        if await page.locator("#menu").is_visible():
            await page.click("#menu")
        await page.click("#settings-open")
        await expect(page.locator("#gen-model")).to_have_value("test-model")
        yield manager, page
        await page.close()


async def test_the_defaults_are_changed_and_say_who_follows_them(
    tmp_path: Path, sock_path: Path, browser: Browser
) -> None:
    async with _general(tmp_path, sock_path, browser) as (manager, page):
        effort = page.locator("#gen-effort-note")
        await expect(page.locator("#st-general")).to_contain_text("next reply")
        await expect(page.locator("#gen-model-note")).to_have_text(
            "2 of 3 chats follow it."
        )
        await expect(effort).to_contain_text("run on medium (built in)")

        await page.fill("#gen-limit", "40%")  # typed, and kept by the other saves
        await page.select_option("#gen-effort", "high")
        await page.click("#gen-effort-form button")
        await expect(effort).to_contain_text("For chats on test-model")
        assert manager.defaults.effort == "high"
        await page.fill("#gen-model", "plain")
        await page.click("#gen-model-form button")
        await expect(effort).to_have_text(
            "plain has no effort levels, so none is sent."
        )
        assert manager.default_model == "plain"
        await expect(page.locator("#gen-limit")).to_have_value("40%")
        await page.click("#gen-limit-form button")
        await expect(page.locator("#gen-limit-note")).to_have_text(
            "3 of 3 chats follow it."
        )

        saved = load_config(Path("config.yaml"))
        assert (saved.default_model, saved.default_effort) == ("plain", "high")
        assert saved.compaction_limit == 0.4


async def test_a_refused_default_says_why_and_keeps_what_was_typed(
    tmp_path: Path, sock_path: Path, browser: Browser
) -> None:
    async with _general(tmp_path, sock_path, browser) as (manager, page):
        await page.fill("#gen-model", "sonet")
        await page.click("#gen-model-form button")
        await expect(page.locator("#toast")).to_contain_text("unknown model 'sonet'")
        await expect(page.locator("#gen-model")).to_have_value("sonet")
        assert manager.default_model == "test-model"


async def test_a_chats_settings_say_when_it_follows_the_defaults(
    tmp_path: Path, sock_path: Path, browser: Browser
) -> None:
    async with _general(tmp_path, sock_path, browser) as (manager, page):
        manager.defaults.effort = "high"
        runs = page.locator("#pol-runs")
        for chat, said in (
            ("Research", ["test-model (follows the default)", "high (follows the"]),
            ("Errands", ["haiku (set for this chat)", "low (the model\u2019s own)"]),
        ):
            await page.locator(f'#buflist li[data-thread="web:{chat}"] .open').click()
            await page.click("#policy-btn")
            for words in said:
                await expect(runs).to_contain_text(words)
            await page.keyboard.press("Escape")


async def test_the_arrow_keys_move_between_the_settings_tabs(
    tmp_path: Path, sock_path: Path, browser: Browser
) -> None:
    async with _general(tmp_path, sock_path, browser) as (_, page):
        await page.focus("#st-tab-general")
        await page.keyboard.press("ArrowRight")
        await expect(page.locator("#st-tab-groups")).to_be_focused()
        await expect(page.locator("#st-groups")).to_be_visible()
        await expect(page.locator("#st-general")).to_be_hidden()


async def test_the_general_tab_fits_a_phone(
    tmp_path: Path, sock_path: Path, browser: Browser
) -> None:
    async with _general(tmp_path, sock_path, browser, PHONE) as (_, page):
        assert await page.evaluate(SPILLING) == []
