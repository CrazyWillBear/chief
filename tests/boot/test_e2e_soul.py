"""Soul from a fresh install to the Settings page, in a real browser (#684).

A new instance is seeded and booted as the daemon does it, its first chat asks the
owner how chief should be, and the suggested Soul they allow on the real card is in
the next prompt and on the Settings page. Only the model is stubbed. Opt-in: marked
``browser`` like the cockpit tests.
"""

from pathlib import Path

import pytest
from playwright.async_api import Browser, Page, expect

from chief.agent.prompt import INSTRUCTIONS_PATH, SOUL_PATH
from chief.home import code_dir
from chief.instance_seed import seed_instance
from tests.boot.browser import live_config, open_settings, serving
from tests.boot.test_e2e_squads import browser, signed_in
from tests.fakes import FakeProvider, text_turn, tool_turn

__all__ = ["browser"]  # fixture

pytestmark = [
    pytest.mark.browser,
    pytest.mark.timeout(120),
    pytest.mark.asyncio(loop_scope="module"),  # the loop its Chromium runs on
]

NEW_SOUL = "# Soul\n\nSOUL684: I am dry and brief."


async def _say(page: Page, text: str) -> None:
    await page.fill("#input", text)
    await page.press("#input", "Enter")


async def test_a_new_owners_answer_becomes_the_soul(
    tmp_path: Path,
    sock_path: Path,
    browser: Browser,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.chdir(tmp_path)
    seed_instance(code_dir(), tmp_path)
    starter = SOUL_PATH.read_text()
    provider = FakeProvider(
        [
            text_turn("How would you like me to be?"),
            tool_turn("suggest_change", {"file": "soul", "new_text": NEW_SOUL}),
            text_turn("asked"),
            text_turn("soul changed"),
            tool_turn(
                "suggest_change", {"file": "instructions", "new_text": "Be brief."}
            ),
            text_turn("asked again"),
            text_turn("left alone"),
        ]
    )
    async with serving(live_config(tmp_path, sock_path), provider) as (_, base_url):
        page = await signed_in(browser, base_url)
        card = page.locator(".approval")
        always = card.get_by_role("button", name="Always")

        await _say(page, "hello")
        await expect(
            page.locator(".msg.chief", has_text="How would you like me to be?")
        ).to_be_visible()
        first = str(provider.calls[0][0])
        assert "how they would like you to be" in first
        assert "I am chief, a personal agent." in first

        await _say(page, "dry and brief")
        await expect(card).to_contain_text("I am chief, a personal agent.")
        await expect(card).to_contain_text("SOUL684")
        await expect(always.first).to_be_visible()
        assert SOUL_PATH.read_text() == starter

        await card.get_by_role("button", name="Allow", exact=True).click()
        await expect(
            page.locator(".msg.chief", has_text="soul changed")
        ).to_be_visible()
        assert SOUL_PATH.read_text().strip() == NEW_SOUL

        await _say(page, "and keep it short everywhere")
        await expect(card).to_contain_text("Be brief.")
        await expect(
            card.get_by_role("button", name="Allow", exact=True)
        ).to_be_visible()
        await expect(always).to_have_count(0)
        assert "SOUL684" in str(provider.calls[4][0])  # the next message's prompt
        await card.get_by_role("button", name="Don\u2019t allow").click()
        await expect(page.locator(".msg.chief", has_text="left alone")).to_be_visible()
        assert not INSTRUCTIONS_PATH.read_text()

        await open_settings(page)
        await page.get_by_role("tab", name="Personality & instructions").click()
        await expect(page.locator("#pf-soul")).to_have_value(NEW_SOUL)
