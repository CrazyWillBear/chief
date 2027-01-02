"""The whole Agents feature (#679), in a real browser against a live daemon.

The owner makes an agent on the page, the chat starts it through ``spawn_agent``,
the owner answers the real card and the run really gets what the file says. Only
the LLM is stubbed. Opt-in: marked ``browser`` like the cockpit tests.
"""

from collections.abc import AsyncIterator
from pathlib import Path

import pytest
import pytest_asyncio
from playwright.async_api import Browser, expect

from chief.config import ProfileSpec, ToolProfile
from chief.persistence.session_files import SessionFiles
from tests.boot.browser import live_config, open_settings, serving
from tests.boot.test_e2e_squads import browser, provider, signed_in
from tests.fakes import FakeProvider, text_turn, tool_turn

__all__ = ["browser", "provider"]  # fixtures

pytestmark = [
    pytest.mark.browser,
    pytest.mark.timeout(120),
    pytest.mark.asyncio(loop_scope="module"),  # the loop its Chromium runs on
]

CONFIG = """\
model_profiles:
  Everyday: {model: test-model}
  Deep: {model: deep-model, effort: high}
default_profile: Everyday
"""

OWL = "You are OWL-679, who works at night."
GENERAL = "You are the general-purpose agent"
SHIPPED = Path(__file__).parents[2] / "core-agents" / "general.md"


@pytest_asyncio.fixture(loop_scope="module")
async def live(
    tmp_path: Path,
    sock_path: Path,
    provider: FakeProvider,
    monkeypatch: pytest.MonkeyPatch,
) -> AsyncIterator[str]:
    """A daemon whose main chat can't read files. Yields its base URL."""
    monkeypatch.chdir(tmp_path)
    Path("config.yaml").write_text(CONFIG)
    # Seeding is the entrypoint's job, so the test lays the shipped file down.
    Path("agents").mkdir()
    Path("agents/general.md").write_text(SHIPPED.read_text())
    config = live_config(
        tmp_path,
        sock_path,
        tool_profiles={
            "lean": ToolProfile(allow=("load_skill", "spawn_agent")),
            "reader": ToolProfile(allow=("read_file",)),
        },
        model_profiles={
            "Everyday": ProfileSpec("test-model"),
            "Deep": ProfileSpec("deep-model", effort="high"),
        },
        default_profile="Everyday",
        typesafe_screen_tools=("shell",),
    )
    async with serving(config, provider) as (_, base):
        SessionFiles().set_tools_list("web:main", ["lean"])
        yield base


def _calls(provider: FakeProvider, prompt: str) -> list[int]:
    """The index of each model call whose system prompt contains ``prompt``."""
    return [i for i, c in enumerate(provider.calls) if prompt in str(c[0]["content"])]


def _offered(provider: FakeProvider, call: int) -> set[str]:
    return {spec.name for spec in provider.tool_specs[call]}


async def test_an_agent_made_on_the_page_runs_with_the_owners_yes_each_time(
    live: str, browser: Browser, provider: FakeProvider
) -> None:
    # Each start is held for its card, so the chat's turn ends and the answer wakes it.
    # ``wait`` puts the run's result in that answer, so the script stays in order.
    owl = tool_turn(
        "spawn_agent", {"name": "Night owl", "task": "count owls", "wait": True}
    )
    general = tool_turn(
        "spawn_agent", {"name": "general", "task": "count cats", "wait": True}
    )
    provider.route(OWL, [text_turn("seven owls")])
    provider.route(GENERAL, [text_turn("two cats")])
    provider.route(
        "GO679",
        [
            *(owl, text_turn("asked"), text_turn("the owl is back")),
            *(owl, text_turn("asked again"), text_turn("the owl was refused")),
            *(general, text_turn("asked"), text_turn("general is back")),
        ],
    )
    page = await signed_in(browser, live)
    card = page.locator(".approval")
    allow = card.get_by_role("button", name="Allow", exact=True)
    always = card.get_by_role("button", name="Always")

    async def say(text: str) -> None:
        await page.fill("#input", text)
        await page.press("#input", "Enter")

    async def answered(reply: str) -> None:
        await expect(page.locator(".msg.chief", has_text=reply)).to_be_visible()
        await expect(card).to_have_count(0)

    await open_settings(page)
    await page.click("#st-tab-agents")
    await page.click("#ag-new")
    await page.fill("#ag-name", "Night owl")
    await page.fill("#ag-instructions", OWL)
    await page.select_option("#ag-model", "Deep")
    await page.get_by_role("radio", name="Its own permission groups").check()
    await page.get_by_role("checkbox", name="reader").check()
    await page.click("#ag-save")
    await expect(page.locator("#ag-dialog")).to_be_hidden()
    await page.click("#buflist li .open >> nth=0")

    await say("GO679")
    for part in ("web:main", "Night owl", "read_file", "count owls"):
        await expect(card).to_contain_text(part)
    await expect(always).to_have_count(0)
    assert not _calls(provider, OWL)
    await allow.click()
    await answered("the owl is back")
    [run] = _calls(provider, OWL)
    assert provider.models[run] == "deep-model"
    assert provider.samplings[run].effort == "high"
    assert "read_file" in _offered(provider, run)

    await say("again")
    await expect(card).to_contain_text("read_file")
    await card.get_by_role("button", name="Don\u2019t allow").click()
    await answered("the owl was refused")
    assert _calls(provider, OWL) == [run]
    assert "denied by the owner" in str(provider.calls[-1][-1]["content"])

    await say("now general")
    # The card any spawn gets with no rule saved for it: it can be saved, and it
    # names no permission beyond the chat's.
    await expect(card).to_contain_text("count cats")
    await expect(card).not_to_contain_text("read_file")
    await expect(always).not_to_have_count(0)
    await allow.click()
    await answered("general is back")
    [run] = _calls(provider, GENERAL)
    assert provider.models[run] == "test-model"
    assert "read_file" not in _offered(provider, run)
