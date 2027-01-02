"""Browser e2e for the card of an agent with more permissions than its chat (#676).

The chat really starts the agent through ``spawn_agent``, the owner answers the
real card, and the run really gets what it listed. Chromium against a real
daemon; only the LLM is stubbed. Opt-in: marked ``browser`` like the cockpit tests.
"""

from collections.abc import AsyncIterator
from pathlib import Path

import pytest
import pytest_asyncio
from playwright.async_api import Browser, expect

from chief.boot.app import App
from chief.config import ToolProfile
from chief.persistence.session_files import SessionFiles
from tests.boot.browser import live_config, serving
from tests.boot.test_e2e_squads import browser, provider, signed_in
from tests.fakes import FakeProvider, text_turn, tool_turn
from tests.subagents.test_spawn_groups_daemon import offered_to_sub
from tests.subagents.test_subagents_async import AGENT_MD, SUB_PROMPT, until

__all__ = ["browser", "provider"]  # fixtures

pytestmark = [
    pytest.mark.browser,
    pytest.mark.timeout(120),
    pytest.mark.asyncio(loop_scope="module"),  # the loop its Chromium runs on
]

PROFILES = {
    "lean": ToolProfile(allow=("load_skill", "spawn_agent")),
    "more": ToolProfile(allow=("load_skill", "read_file")),
}


@pytest_asyncio.fixture(loop_scope="module")
async def live(
    tmp_path: Path,
    sock_path: Path,
    provider: FakeProvider,
    monkeypatch: pytest.MonkeyPatch,
) -> AsyncIterator[tuple[App, str]]:
    """A daemon whose main chat has less than its researcher agent."""
    monkeypatch.chdir(tmp_path)
    agents = tmp_path / "agents"
    agents.mkdir()
    (agents / "researcher.md").write_text(AGENT_MD.replace("[full]", "[more]"))
    config = live_config(
        tmp_path,
        sock_path,
        agents_dir=agents,
        tool_profiles=PROFILES,
        typesafe_screen_tools=("shell",),
    )
    async with serving(config, provider) as served:
        SessionFiles().set_tools_list("web:main", ["lean"])
        yield served


async def test_the_owner_approves_each_start_on_its_card(
    live: tuple[App, str], browser: Browser, provider: FakeProvider
) -> None:
    _, base_url = live
    spawn = tool_turn("spawn_agent", {"name": "researcher", "task": "dig it all up"})
    provider.route(SUB_PROMPT, [text_turn("found it")])
    provider.route("AGAIN676", [spawn, text_turn("asked again")])
    provider.route("from subagent", [text_turn("the agent is back")])
    provider.route("GO676", [spawn, text_turn("asked"), text_turn("allowed")])
    page = await signed_in(browser, base_url)
    card = page.locator(".approval")

    await page.fill("#input", "GO676")
    await page.press("#input", "Enter")
    for part in ("web:main", "researcher", "read_file", "dig it all up"):
        await expect(card).to_contain_text(part)
    await expect(card.get_by_role("button", name="Always")).to_have_count(0)
    assert not offered_to_sub(provider)

    await card.get_by_role("button", name="Allow", exact=True).click()
    await expect(
        page.locator(".msg.chief", has_text="the agent is back")
    ).to_be_visible()
    await until(lambda: bool(offered_to_sub(provider)))
    assert "read_file" in offered_to_sub(provider)[0]

    await page.fill("#input", "AGAIN676")
    await page.press("#input", "Enter")
    await expect(card).to_have_count(1)
    assert len(offered_to_sub(provider)) == 1
