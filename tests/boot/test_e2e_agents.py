"""The Settings page's Agents section (#677), in a real browser against a live daemon.

The page writes a real agent file, and the chat then really starts that agent
through ``spawn_agent``. Only the LLM is stubbed.
"""

from collections.abc import AsyncIterator
from pathlib import Path

import pytest
import pytest_asyncio
from playwright.async_api import Browser, Locator, Page, expect

from chief.boot.app import App
from chief.config import ProfileSpec, ToolProfile
from tests.boot.browser import live_config, open_settings, serving
from tests.boot.test_e2e_permission_groups import SPILLING
from tests.boot.test_e2e_squads import browser, provider, signed_in
from tests.boot.test_settings_panel import PHONE
from tests.fakes import FakeProvider, Turn, calls_prompted, text_turn, tool_turn
from tests.subagents.test_subagents_async import until

__all__ = ["browser", "provider"]  # fixtures

pytestmark = [
    pytest.mark.browser,
    pytest.mark.timeout(120),
    pytest.mark.asyncio(loop_scope="module"),  # the loop its Chromium runs on
]

HAND = """\
---
name: hand
description: Written by hand
tools: [read_file]
deny_tools: [shell]
---
Do it by hand.
"""

UNTOUCHED = "Schedules and instructions that name"

CONFIG = """\
model_profiles:
  Everyday: {model: test-model}
  Deep: {model: deep-model}
default_profile: Everyday
tool_profiles:
  diary: {allow: [load_skill]}
"""


@pytest_asyncio.fixture(loop_scope="module")
async def live(
    tmp_path: Path,
    sock_path: Path,
    provider: FakeProvider,
    monkeypatch: pytest.MonkeyPatch,
) -> AsyncIterator[tuple[App, str, Path]]:
    monkeypatch.chdir(tmp_path)
    Path("config.yaml").write_text(CONFIG)
    agents = tmp_path / "agents"
    agents.mkdir()
    (agents / "hand.md").write_text(HAND)
    (agents / "general.md").write_text("---\nname: general\n---\nAnything.\n")
    (agents / "broken.md").write_text("---\nname: broken\ntools: 3\n---\nOops.\n")
    config = live_config(
        tmp_path,
        sock_path,
        agents_dir=agents,
        tool_profiles={"diary": ToolProfile(allow=("load_skill",))},
        model_profiles={
            "Everyday": ProfileSpec("test-model"),
            "Deep": ProfileSpec("deep-model"),
        },
        default_profile="Everyday",
        typesafe_screen_tools=("shell",),
    )
    async with serving(config, provider) as (app, base):
        yield app, base, agents


async def _agents_page(browser: Browser, base: str) -> Page:
    page = await signed_in(browser, base)
    await open_settings(page)
    await page.click("#st-tab-agents")
    await expect(page.locator("#ag-list > li")).to_have_count(3)
    return page


def _row(page: Page, name: str) -> Locator:
    return page.locator("#ag-list > li").filter(
        has=page.get_by_role("heading", name=name, exact=True)
    )


def _spawning(marker: str) -> Turn:
    return tool_turn("spawn_agent", {"name": "Night owl", "task": f"task {marker}"})


async def _spawn(page: Page, provider: FakeProvider, marker: str, prompt: str) -> None:
    """Have the chat start ``Night owl``, and wait for the run's model call."""
    await page.click("#buflist li .open >> nth=0")
    await page.fill("#input", marker)
    await page.press("#input", "Enter")
    # The card every spawn gets. The agent has nothing the chat lacks.
    await (
        page.locator(".approval")
        .get_by_role("button", name="Allow", exact=True)
        .click()
    )
    await until(lambda: bool(_run_models(provider, prompt)))


def _run_models(provider: FakeProvider, prompt: str) -> list[str]:
    """The model of each call a subagent with these instructions made."""
    return [provider.models[i] for i in calls_prompted(provider, prompt)]


async def test_an_agent_is_made_changed_and_deleted_and_runs_use_it(
    live: tuple[App, str, Path], browser: Browser, provider: FakeProvider
) -> None:
    _, base, agents = live
    # The subagents' routes first: their tasks hold the chat's marker.
    provider.route("HOOT1", [text_turn("found")])
    provider.route("HOOT2", [text_turn("found")])
    chat = [
        turn
        for marker in ("GO1", "GO2")
        for turn in (
            _spawning(marker),
            text_turn(f"started {marker}"),
            text_turn(f"{marker} is back"),
        )
    ]
    provider.route("GO1", chat)
    page = await _agents_page(browser, base)

    await page.click("#ag-new")
    await expect(page.get_by_role("radio", name="Same as the chat")).to_be_checked()
    await expect(page.locator("#ag-model")).to_have_value("")
    await page.fill("#ag-name", "Night owl")
    await page.fill("#ag-description", "Works late")
    await page.fill("#ag-instructions", "HOOT1 at night.")
    await page.click("#ag-save")

    await expect(_row(page, "Night owl")).to_contain_text("Same as the chat")
    assert (agents / "Night owl.md").is_file()
    await _spawn(page, provider, "GO1", "HOOT1")
    assert _run_models(provider, "HOOT1")[0] == "test-model"
    await expect(page.locator(".msg.chief", has_text="GO1 is back")).to_be_visible()

    await open_settings(page)
    await _row(page, "Night owl").get_by_role("button", name="Edit").click()
    await page.fill("#ag-instructions", "HOOT2 at dawn.")
    await page.select_option("#ag-model", "Deep")
    await page.get_by_role("radio", name="Its own permission groups").check()
    await page.get_by_role("checkbox", name="diary").check()
    await page.click("#ag-save")

    await expect(_row(page, "Night owl")).to_contain_text("diary")
    diary = page.locator('#pg-list > li[data-name="diary"]')
    await page.click("#st-tab-groups")
    await expect(diary).to_contain_text("Night owl")
    await _spawn(page, provider, "GO2", "HOOT2")
    assert _run_models(provider, "HOOT2")[0] == "deep-model"

    await open_settings(page)
    await page.click("#st-tab-agents")
    await (
        _row(page, "Night owl")
        .get_by_role("button", name="Delete Night owl", exact=True)
        .click()
    )
    await expect(page.locator("#ask-body")).to_contain_text(UNTOUCHED)
    await page.click("#ask-ok")
    await expect(_row(page, "Night owl")).to_have_count(0)
    assert not (agents / "Night owl.md").exists()
    await page.click("#st-tab-groups")
    await expect(diary).not_to_contain_text("Night owl")


async def test_a_hand_written_file_keeps_what_the_page_does_not_show(
    live: tuple[App, str, Path], browser: Browser
) -> None:
    _, base, agents = live
    page = await _agents_page(browser, base)

    edit = _row(page, "hand").get_by_role("button", name="Edit hand", exact=True)
    await edit.click()
    await expect(page.locator("#ag-extra")).to_contain_text("tools: read_file")
    await expect(page.locator("#ag-extra")).to_contain_text("deny_tools: shell")
    await expect(page.locator("#ag-instructions")).to_have_value("Do it by hand.")
    await page.fill("#ag-description", "Still by hand")

    # Changed on disk meanwhile: refused, and what was typed stays.
    (agents / "hand.md").write_text(HAND.replace("by hand.", "by HAND."))
    await page.click("#ag-save")
    await expect(page.locator("#ag-problem")).to_contain_text("changed")
    await expect(page.locator("#ag-description")).to_have_value("Still by hand")
    assert "Still by hand" not in (agents / "hand.md").read_text()

    page.once("dialog", lambda d: d.accept())
    await page.click("#ag-cancel")
    await _row(page, "hand").get_by_role("button", name="Edit").click()
    await page.fill("#ag-description", "Still by hand")
    await page.click("#ag-save")
    await expect(_row(page, "hand")).to_contain_text("Still by hand")
    text = (agents / "hand.md").read_text()
    assert "tools: [read_file]\ndeny_tools: [shell]\n" in text
    await expect(page.locator("#toast")).not_to_contain_text(UNTOUCHED)

    await edit.click()
    await page.fill("#ag-name", "helper")
    await page.click("#ag-save")
    await expect(page.locator("#toast")).to_contain_text(
        f"{UNTOUCHED} \u201chand\u201d"
    )

    await page.click("#ag-new")
    await page.fill("#ag-name", "Helper")
    await page.click("#ag-save")
    await expect(page.locator("#ag-problem")).to_contain_text("already")


async def test_a_broken_file_is_fixed_and_general_warns(
    live: tuple[App, str, Path], browser: Browser
) -> None:
    _, base, agents = live
    page = await _agents_page(browser, base)
    await expect(_row(page, "broken")).to_contain_text("tools must be a list")

    await _row(page, "broken").get_by_role("button", name="Edit").click()
    await expect(page.locator("#ag-name")).to_be_hidden()
    await page.fill("#ag-text", "---\nname: broken\n---\nFine.\n")
    await page.click("#ag-save")
    await expect(_row(page, "broken")).not_to_contain_text("tools must be a list")
    assert "Fine." in (agents / "broken.md").read_text()

    await _row(page, "general").get_by_role("button", name="Delete").click()
    await expect(page.locator("#ask-body")).to_contain_text(
        "puts its own copy back at the next start"
    )
    await expect(page.locator("#ask-body")).to_contain_text(UNTOUCHED)
    await page.click("#ask-cancel")
    assert (agents / "general.md").exists()


async def test_the_editor_fits_a_phone(
    live: tuple[App, str, Path], browser: Browser
) -> None:
    _, base, _ = live
    page = await _agents_page(browser, base)
    await page.set_viewport_size(PHONE)

    await _row(page, "hand").get_by_role("button", name="Edit").click()

    assert await page.evaluate(SPILLING) == []


async def test_an_unrelated_save_keeps_a_description_of_several_lines(
    live: tuple[App, str, Path], browser: Browser
) -> None:
    _, base, agents = live
    path = agents / "hand.md"
    block = "description: |\n  First line\n  Second line\n"
    path.write_text(HAND.replace("description: Written by hand\n", block))
    page = await _agents_page(browser, base)

    await _row(page, "hand").get_by_role("button", name="Edit").click()
    await page.fill("#ag-instructions", "Do it again.")
    await page.click("#ag-save")

    await expect(page.locator("#ag-dialog")).to_be_hidden()
    assert block in path.read_text()
    assert "Do it again." in path.read_text()


async def test_the_list_is_read_again_when_its_tab_is_picked(
    live: tuple[App, str, Path], browser: Browser
) -> None:
    _, base, agents = live
    page = await _agents_page(browser, base)
    await page.click("#st-tab-groups")
    (agents / "later.md").write_text("---\nname: later\n---\nLater.\n")

    await page.click("#st-tab-agents")

    await expect(_row(page, "later")).to_be_visible()


async def test_deleting_the_chat_behind_settings_leaves_the_open_editor_alone(
    live: tuple[App, str, Path], browser: Browser
) -> None:
    _, base, _ = live
    page = await signed_in(browser, base)
    await page.evaluate("postJSON('/send', {thread: 'web:other', text: 'hi'})")
    await expect(page.locator("#buflist")).to_contain_text("other")
    await page.evaluate("loadSessions().then(() => switchTo('web:other'))")
    await open_settings(page)
    await page.click("#st-tab-agents")
    await _row(page, "general").get_by_role("button", name="Edit general").click()
    await page.fill("#ag-instructions", "half written")

    await page.evaluate("eraseChat('web:other', [], false)")

    await expect(page.locator("#buflist")).not_to_contain_text("other")
    await expect(page.locator("#ag-instructions")).to_have_value("half written")
    await expect(page.locator("#ag-instructions")).to_be_visible()
    await page.close()
