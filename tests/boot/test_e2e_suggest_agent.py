"""Browser e2e for chief's suggested agent (#678).

Chief really calls ``suggest_agent``, the owner answers the real card, the real file
is written and ``spawn_agent`` runs it. Chromium against a real daemon; only the LLM
is stubbed. Opt-in: marked ``browser`` like the cockpit tests.
"""

from collections.abc import AsyncIterator
from pathlib import Path

import pytest
import pytest_asyncio
from playwright.async_api import Browser, expect

from chief.boot.app import App
from tests.boot.browser import live_config, serving
from tests.boot.test_e2e_squads import browser, provider, signed_in
from tests.fakes import FakeProvider, text_turn, tool_turn
from tests.subagents.test_subagents_async import until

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
        yield served


async def test_the_owner_approves_a_suggested_agent_and_it_is_used(
    live: tuple[App, str], browser: Browser, provider: FakeProvider
) -> None:
    _, base_url = live
    agent = Path("agents/helper.md")
    suggest = tool_turn(
        "suggest_agent",
        {
            "name": "helper",
            "description": "Digs things up",
            "instructions": "You are HELPER-PROMPT.",
        },
    )
    spawn = tool_turn("spawn_agent", {"name": "helper", "task": "dig"})
    provider.route("You are a subagent", [text_turn("found it")])
    provider.route("from subagent", [text_turn("the agent is back")])
    provider.route("USE678", [spawn, text_turn("started")])
    provider.route("GO678", [suggest, text_turn("asked"), text_turn("it is saved")])
    page = await signed_in(browser, base_url)
    card = page.locator(".approval")

    await page.fill("#input", "GO678")
    await page.press("#input", "Enter")
    for part in (
        "helper",
        "Digs things up",
        "You are HELPER-PROMPT.",
        "Same as the chat",
        "default profile",
    ):
        await expect(card).to_contain_text(part)
    await expect(card.get_by_role("button", name="Always")).to_have_count(0)
    assert not agent.exists()

    await card.get_by_role("button", name="Allow", exact=True).click()
    await expect(page.locator(".msg.chief", has_text="it is saved")).to_be_visible()
    assert "HELPER-PROMPT" in agent.read_text()

    await page.fill("#input", "USE678")
    await page.press("#input", "Enter")
    # The start's own card, as for any spawn with no rule saved for it.
    await expect(card).to_contain_text("spawn_agent")
    await card.get_by_role("button", name="Allow", exact=True).click()
    await until(
        lambda: any("HELPER-PROMPT" in str(c[0]["content"]) for c in provider.calls)
    )
    await expect(
        page.locator(".msg.chief", has_text="the agent is back")
    ).to_be_visible()
