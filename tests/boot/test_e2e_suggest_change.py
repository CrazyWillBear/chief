"""Browser e2e for chief's suggested changes to Soul and the Instructions (#682).

Chief really calls ``suggest_change``, the owner answers the real card and the real
file changes. Chromium against a real daemon; only the LLM is stubbed. Opt-in:
marked ``browser`` like the cockpit tests.
"""

from collections.abc import AsyncIterator
from pathlib import Path

import pytest
import pytest_asyncio
from playwright.async_api import Browser, expect

from chief.agent.prompt import INSTRUCTIONS_PATH, SOUL_PATH
from chief.boot.app import App
from tests.boot.browser import live_config, serving
from tests.boot.test_e2e_squads import browser, provider, signed_in
from tests.fakes import FakeProvider, text_turn, tool_turn

__all__ = ["browser", "provider"]  # fixtures

pytestmark = [
    pytest.mark.browser,
    pytest.mark.timeout(120),
    pytest.mark.asyncio(loop_scope="module"),  # the loop its Chromium runs on
]


@pytest_asyncio.fixture(loop_scope="module")
async def live(
    tmp_path: Path,
    sock_path: Path,
    provider: FakeProvider,
    monkeypatch: pytest.MonkeyPatch,
) -> AsyncIterator[tuple[App, str]]:
    monkeypatch.chdir(tmp_path)
    config = live_config(tmp_path, sock_path, typesafe_screen_tools=("shell",))
    async with serving(config, provider) as served:
        for path in (SOUL_PATH, INSTRUCTIONS_PATH):
            path.write_text("the OLD text\n")
        yield served


@pytest.mark.parametrize(
    ("file", "path", "always"),
    [("soul", SOUL_PATH, True), ("instructions", INSTRUCTIONS_PATH, False)],
)
async def test_nothing_is_written_before_the_owners_yes_on_the_card(
    live: tuple[App, str],
    browser: Browser,
    provider: FakeProvider,
    file: str,
    path: Path,
    always: bool,
) -> None:
    _, base_url = live
    call = tool_turn("suggest_change", {"file": file, "new_text": "the NEW text"})
    provider.route("GO682", [call, text_turn("asked"), text_turn("it is changed")])
    page = await signed_in(browser, base_url)
    card = page.locator(".approval")

    await page.fill("#input", "GO682")
    await page.press("#input", "Enter")
    for part in ("the OLD text", "the NEW text", path.name):
        await expect(card).to_contain_text(part)
    await expect(card.get_by_role("button", name="Always here")).to_have_count(
        int(always)
    )
    assert path.read_text() == "the OLD text\n"

    await card.get_by_role("button", name="Allow", exact=True).click()
    await expect(page.locator(".msg.chief", has_text="it is changed")).to_be_visible()
    assert path.read_text() == "the NEW text\n"
