"""Browser e2e for a chat's status over its life (#495): real turns, a failed one and a
restart, with the open page's status compared with the server's at every step. Only the
LLM is stubbed. Opt-in: marked ``browser`` like the other e2e tests.
"""

import asyncio
from pathlib import Path

import pytest
from playwright.async_api import Browser, Page, expect

from chief.provider.base import ProviderError
from tests.boot.browser import live_config, serving
from tests.boot.test_e2e_squads import (
    _row,
    browser,
    provider,
    signed_in,
)
from tests.fakes import FakeProvider, text_turn

__all__ = ["browser", "provider"]  # fixtures

pytestmark = [pytest.mark.browser, pytest.mark.timeout(120)]

ALPHA = "web:alpha"


async def _agrees_on(page: Page, base_url: str, status: str) -> None:
    """Wait for the page to reach a status by itself, and check the server says it too.

    The page is only watched: asking it to reload its list would hide a missed frame.
    """
    await page.wait_for_function(
        "([tk, want]) => statusOf[tk]?.status === want", arg=[ALPHA, status]
    )
    listed = await (await page.request.get(f"{base_url}/sessions")).json()
    [server] = [
        {"status": row["status"], "reason": row["reason"]}
        for row in listed
        if row["thread"] == ALPHA
    ]
    shown = await page.evaluate(
        "(tk) => ({status: statusOf[tk].status, reason: statusOf[tk].reason})", ALPHA
    )
    assert shown == server
    await expect(_row(page, "alpha").locator(".icon")).to_have_attribute(
        "data-status", status
    )


async def test_the_page_and_the_server_agree_through_turns_an_error_and_a_restart(
    tmp_path: Path, sock_path: Path, browser: Browser, provider: FakeProvider
) -> None:
    config = live_config(tmp_path, sock_path)
    provider.route(
        "PING", [text_turn("one"), ProviderError("proxy down"), text_turn("two")]
    )
    gate = provider.gate = asyncio.Event()  # holds each turn at the model until set

    async with serving(config, provider) as (app, base_url):
        await app.store.ensure_session(ALPHA, "web")
        page = await signed_in(browser, base_url)

        async def send() -> None:
            sent = await page.request.post(
                f"{base_url}/send", data={"thread": ALPHA, "text": "PING"}
            )
            assert sent.ok

        await _agrees_on(page, base_url, "idle")
        await send()
        await _agrees_on(page, base_url, "working")
        gate.set()
        await _agrees_on(page, base_url, "idle")
        await send()
        await _agrees_on(page, base_url, "error")

    # Dropped while the daemon is down: only what the next one says can bring it back.
    await expect(page.locator("#conn-label")).not_to_have_text("Connected")
    await page.evaluate("(tk) => forgetStatus(tk)", ALPHA)
    gate.clear()
    async with serving(config, provider):
        await _agrees_on(page, base_url, "error")
        await send()
        await _agrees_on(page, base_url, "working")
        gate.set()
        await _agrees_on(page, base_url, "idle")
