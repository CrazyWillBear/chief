"""The Settings page's Profiles section, in a real browser against a live daemon."""

import os
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

import httpx
import pytest
from playwright.async_api import (
    Browser,
    Dialog,
    Locator,
    Page,
    ViewportSize,
    expect,
)

from chief.agent.manager import SessionManager
from chief.boot.app import App
from chief.config import AliasSpec, BackendSpec, ProfileSpec, load_config
from tests.boot.browser import live_config, login, open_settings, serving
from tests.boot.test_e2e_permission_groups import DESKTOP, SPILLING
from tests.boot.test_e2e_squads import browser
from tests.boot.test_settings_panel import PHONE
from tests.fakes import FakeProvider, text_turn

__all__ = ["browser"]  # fixture

pytestmark = [
    pytest.mark.browser,
    pytest.mark.timeout(120),
    pytest.mark.asyncio(loop_scope="module"),  # the loop its Chromium runs on
]

CONFIG = """\
model_profiles:
  Everyday: {model: test-model}
  Deep: {model: big, effort: high, autocompact: 500000}
default_profile: Everyday
"""


@dataclass
class _Rig:
    app: App
    manager: SessionManager
    page: Page
    base: str
    provider: FakeProvider


@asynccontextmanager
async def _profiles(
    tmp_path: Path,
    sock_path: Path,
    browser: Browser,
    size: ViewportSize = DESKTOP,
    theme: Literal["light", "dark"] = "light",
    **overrides: Any,
) -> AsyncIterator[_Rig]:
    """A daemon with two profiles and two chats, one on Deep, at the section.

    ``big`` holds 1M, ``small`` 200k and takes no effort; no other window is known.
    """
    Path("config.yaml").write_text(CONFIG)
    config = live_config(
        tmp_path,
        sock_path,
        provider_backends={"proxy": BackendSpec("http://127.0.0.1:9", "")},
        provider_aliases={
            "big": AliasSpec("proxy", "b"),
            "small": AliasSpec("proxy", "s", effort="off"),
        },
        compaction_windows={"big": 1_000_000, "small": 200_000},
        model_profiles={
            "Everyday": ProfileSpec("test-model"),
            "Deep": ProfileSpec("big", "high", 500_000),
        },
        default_profile="Everyday",
        **overrides,
    )
    provider = FakeProvider([text_turn("ok")])
    async with serving(config, provider) as (app, base):
        manager = app.dispatcher._manager
        await app.store.ensure_session("web:Research", "web")
        await manager.pick_profile("web:Errands", "web", "Deep")
        await manager.set_effort("web:Errands", "web", "low")
        page = await browser.new_page(viewport=size, color_scheme=theme)
        await login(page, base)
        await open_settings(page)
        await expect(page.locator("#pr-table tbody")).to_have_count(2)
        yield _Rig(app, manager, page, base, provider)
        await page.close()


def _saved() -> dict[str, ProfileSpec]:
    return load_config(Path("config.yaml")).model_profiles


def _row(page: Page, name: str) -> Locator:
    return page.locator("#pr-table tbody").filter(
        has=page.get_by_role("button", name=name, exact=True)
    )


async def _open(page: Page, name: str) -> None:
    await _row(page, name).get_by_role("button", name=name, exact=True).click()
    await expect(page.locator("#pr-name")).to_have_value(name)


async def test_the_routes_need_the_owners_login(
    tmp_path: Path, sock_path: Path, browser: Browser
) -> None:
    async with _profiles(tmp_path, sock_path, browser) as rig:
        async with httpx.AsyncClient() as stranger:
            assert (await stranger.get(f"{rig.base}/profiles")).status_code == 401
            for action in ("check", "save", "default", "duplicate", "delete"):
                reply = await stranger.post(f"{rig.base}/profiles/{action}", json={})
                assert reply.status_code == 401, action


async def test_a_new_profile_is_edited_saved_and_runs_a_chats_next_turn(
    tmp_path: Path, sock_path: Path, browser: Browser
) -> None:
    async with _profiles(tmp_path, sock_path, browser) as rig:
        page = rig.page
        await page.click("#pr-new")
        await expect(page.locator("#pr-name")).to_be_focused()
        await page.fill("#pr-name", "Quick")
        await page.click("#pr-save")
        await expect(_row(page, "Quick")).to_contain_text("test-model")

        save = page.locator("#pr-save")
        await expect(save).to_be_disabled()
        await expect(page.locator("#pr-unsaved")).to_be_hidden()
        await page.fill("#pr-model", "big")
        await page.get_by_label("xhigh").check()
        await page.fill("#pr-limit", "40%")
        await expect(page.locator("#pr-unsaved")).to_have_text("Not saved")
        await save.click()
        await expect(page.locator("#toast")).to_contain_text("next reply")
        await expect(page.locator("#pr-unsaved")).to_be_hidden()

        await page.reload()
        await open_settings(page)
        await expect(_row(page, "Quick")).to_contain_text("xhigh")
        await expect(_row(page, "Quick")).to_contain_text("400k of 1M")
        assert _saved()["Quick"] == ProfileSpec("big", "xhigh", 0.4)

        await rig.manager.pick_profile("web:Research", "web", "Quick")
        await page.locator('#buflist li[data-thread="web:Research"] .open').click()
        await page.fill("#input", "hello")
        await page.keyboard.press("Enter")
        await expect(page.locator("#log")).to_contain_text("ok")
        assert rig.provider.models == ["big"]
        assert rig.provider.samplings[0].effort == "xhigh"


async def test_a_limit_too_high_for_the_model_is_lowered_and_said(
    tmp_path: Path, sock_path: Path, browser: Browser
) -> None:
    async with _profiles(tmp_path, sock_path, browser) as rig:
        page = rig.page
        await _open(page, "Deep")
        await expect(page.locator("#pr-holds")).to_have_text("Holds 1M.")
        warning, limit = page.locator("#pr-warning"), page.locator("#pr-limit")
        ends = page.locator("#pr-window")

        async def use(model: str) -> None:
            await page.fill("#pr-model", model)
            await page.locator("#pr-model").blur()

        async def lowered_to(holds: str, tokens: str) -> None:
            await expect(warning).to_contain_text(f"{holds}, so this was lowered to")
            await expect(warning).to_contain_text(f"to {tokens}.")
            await expect(ends).to_contain_text(f"Shortened at {tokens}")
            await expect(limit).to_have_value("999k")  # what was typed stays

        await limit.fill("999k")
        await limit.blur()
        await lowered_to("big holds 1000k", "950k")
        await use("small")
        await lowered_to("small holds 200k", "190k")
        await use("big")  # trying a smaller model costs nothing
        await lowered_to("big holds 1000k", "950k")
        await use("small")
        await lowered_to("small holds 200k", "190k")
        await expect(ends).to_contain_text("at most 190k")
        await expect(page.locator("#pr-noeffort")).to_have_text(
            "small has no effort levels, so none is sent."
        )
        for radio in await page.locator("input[name=pr-effort]").all():
            await expect(radio).to_be_disabled()
        await page.click("#pr-save")
        await expect(page.locator("#pr-unsaved")).to_be_hidden()
        await expect(limit).to_have_value("190k")
        assert _saved()["Deep"] == ProfileSpec("small", "high", 190_000)

        await page.fill("#pr-model", "vendor/new")
        await page.locator("#pr-model").blur()
        await expect(page.locator("#pr-holds")).to_contain_text(
            "Chief doesn\u2019t know how much vendor/new holds"
        )


async def test_deleting_a_profile_in_use_names_its_chats_and_moves_them(
    tmp_path: Path, sock_path: Path, browser: Browser
) -> None:
    async with _profiles(tmp_path, sock_path, browser) as rig:
        page = rig.page
        await _open(page, "Everyday")
        await expect(page.locator("#pr-delete")).to_have_count(0)
        await _open(page, "Deep")
        await expect(page.locator(".pr-users")).to_contain_text("Errands own effort")

        await page.click("#pr-delete")
        await expect(page.locator("#ask-body")).to_contain_text("Errands")
        await page.click("#ask-cancel")
        assert "Deep" in _saved()
        await page.click("#pr-delete")
        await page.click("#ask-ok")

        await expect(page.locator("#pr-table tbody")).to_have_count(1)
        assert list(_saved()) == ["Everyday"]
        assert rig.manager.files.profile("web:Errands") is None
        assert rig.manager.files.effort("web:Errands") is None


async def test_duplicate_and_make_default_act_at_once(
    tmp_path: Path, sock_path: Path, browser: Browser
) -> None:
    async with _profiles(tmp_path, sock_path, browser) as rig:
        page = rig.page
        await _open(page, "Deep")
        await page.click("#pr-duplicate")
        await expect(page.locator("#pr-name")).to_have_value("Deep copy")
        await page.click("#pr-default")
        await expect(_row(page, "Deep copy")).to_contain_text("default")
        await expect(page.locator("#pr-delete")).to_have_count(0)
        assert load_config(Path("config.yaml")).default_profile == "Deep copy"


async def test_a_save_over_a_change_made_elsewhere_is_refused(
    tmp_path: Path, sock_path: Path, browser: Browser
) -> None:
    async with _profiles(tmp_path, sock_path, browser) as rig:
        first = rig.page
        second = await browser.new_page(viewport=DESKTOP)
        await login(second, rig.base)
        await open_settings(second)
        await _open(first, "Deep")
        await _open(second, "Deep")
        await first.get_by_label("low", exact=True).check()
        await second.get_by_label("max").check()
        await second.click("#pr-save")
        await expect(second.locator("#pr-unsaved")).to_be_hidden()

        await first.click("#pr-save")
        await expect(first.locator("#toast")).to_contain_text("changed somewhere else")
        assert _saved()["Deep"].effort == "max"
        await expect(first.get_by_label("low", exact=True)).to_be_checked()
        await first.click("#pr-discard")
        await expect(first.get_by_label("max")).to_be_checked()
        await second.close()


async def test_unsaved_changes_are_not_dropped_without_a_yes(
    tmp_path: Path, sock_path: Path, browser: Browser
) -> None:
    async with _profiles(tmp_path, sock_path, browser) as rig:
        page = rig.page
        await _open(page, "Deep")
        await page.fill("#pr-name", "Deeper")
        page.once("dialog", lambda dialog: dialog.dismiss())
        await page.locator('#buflist li[data-thread="web:Research"] .open').click()
        await expect(page.locator("#pr-name")).to_have_value("Deeper")
        page.once("dialog", lambda dialog: dialog.accept())
        await page.click("#pr-discard")
        await expect(page.locator("#pr-name")).to_have_value("Deep")


async def test_a_chats_settings_say_when_it_follows_the_defaults(
    tmp_path: Path, sock_path: Path, browser: Browser
) -> None:
    async with _profiles(tmp_path, sock_path, browser) as rig:
        page = rig.page
        rig.manager.change_default_profile(effort="high")
        runs = page.locator("#pol-runs")
        for chat, said in (
            ("Research", ["test-model (follows the default)", "high (follows the"]),
            ("Errands", ["big (from its profile)", "low (set for this chat)"]),
        ):
            await page.locator(f'#buflist li[data-thread="web:{chat}"] .open').click()
            await page.click("#policy-btn")
            for words in said:
                await expect(runs).to_contain_text(words)
            await page.keyboard.press("Escape")


async def test_the_table_works_by_keyboard(
    tmp_path: Path, sock_path: Path, browser: Browser
) -> None:
    async with _profiles(tmp_path, sock_path, browser) as rig:
        page = rig.page
        toggle = _row(page, "Deep").get_by_role("button", name="Deep", exact=True)
        await toggle.focus()
        await page.keyboard.press("Enter")
        await expect(toggle).to_be_focused()
        await expect(toggle).to_have_attribute("aria-expanded", "true")
        await page.get_by_label("high", exact=True).focus()
        await page.keyboard.press("ArrowRight")
        await expect(page.get_by_label("xhigh")).to_be_checked()
        await page.locator("#pr-save").focus()
        await page.keyboard.press("Enter")
        await expect(page.locator("#pr-unsaved")).to_be_hidden()
        assert _saved()["Deep"].effort == "xhigh"
        await toggle.focus()
        await page.keyboard.press(" ")
        await expect(toggle).to_have_attribute("aria-expanded", "false")


@pytest.mark.parametrize("size", [DESKTOP, PHONE], ids=["desktop", "phone"])
@pytest.mark.parametrize("theme", ["light", "dark"])
async def test_the_section_fits_and_is_drawn(
    tmp_path: Path,
    sock_path: Path,
    browser: Browser,
    size: ViewportSize,
    theme: Literal["light", "dark"],
) -> None:
    async with _profiles(tmp_path, sock_path, browser, size, theme) as rig:
        page = rig.page
        await _open(page, "Deep")
        assert await page.evaluate(SPILLING) == []
        if shots := os.environ.get("CHIEF_SHOTS"):
            await page.screenshot(path=f"{shots}/profiles-{size['width']}-{theme}.png")


async def test_a_rename_asks_before_changing_agent_files(
    tmp_path: Path, sock_path: Path, browser: Browser
) -> None:
    async with _profiles(tmp_path, sock_path, browser) as rig:
        page = rig.page
        agent = Path("agents/helper.md")
        agent.parent.mkdir(exist_ok=True)
        agent.write_text("---\nname: helper\nmodel: Deep\n---\nDo it.\n")
        await _open(page, "Deep")
        await page.fill("#pr-name", "Deeper")
        await page.click("#pr-save")
        await expect(page.locator("#ask-body")).to_contain_text("helper.md")
        await page.click("#ask-cancel")
        assert "Deep" in _saved() and "model: Deep\n" in agent.read_text()
        await expect(page.locator("#pr-name")).to_have_value("Deeper")

        await page.click("#pr-save")
        await page.click("#ask-ok")

        await expect(_row(page, "Deeper")).to_be_visible()
        assert list(_saved()) == ["Everyday", "Deeper"]
        assert 'model: "Deeper"' in agent.read_text()


async def test_clearing_the_default_profiles_limit_previews_the_built_in_one(
    tmp_path: Path, sock_path: Path, browser: Browser
) -> None:
    async with _profiles(tmp_path, sock_path, browser) as rig:
        page = rig.page
        limit, ends = page.locator("#pr-limit"), page.locator("#pr-window")
        await _open(page, "Everyday")
        await limit.fill("40k")
        await page.click("#pr-save")
        await expect(page.locator("#pr-unsaved")).to_be_hidden()
        await expect(ends).to_contain_text("Shortened at 40k")
        await limit.fill("")
        await limit.blur()
        # The built-in 300k, which this model's window holds to 57k.
        await expect(ends).to_contain_text("Shortened at 57k")


async def test_the_new_profile_row_asks_before_dropping_what_was_typed(
    tmp_path: Path, sock_path: Path, browser: Browser
) -> None:
    async with _profiles(tmp_path, sock_path, browser) as rig:
        page = rig.page
        await page.click("#pr-new")
        await page.fill("#pr-name", "Quick")
        toggle = page.locator("#pr-table .pr-toggle").first
        asked: list[str] = []

        async def answer(dialog: Dialog) -> None:
            asked.append(dialog.message)
            await (dialog.dismiss() if len(asked) == 1 else dialog.accept())

        page.on("dialog", answer)
        await toggle.click()
        assert asked == ["Discard your changes to the new profile?"]
        await expect(page.locator("#pr-name")).to_have_value("Quick")
        await toggle.click()
        await expect(page.locator("#pr-name")).to_have_count(0)


async def test_a_draft_of_a_profile_removed_elsewhere_is_dropped_and_said(
    tmp_path: Path, sock_path: Path, browser: Browser
) -> None:
    async with _profiles(tmp_path, sock_path, browser) as rig:
        page = rig.page
        broke: list[str] = []
        page.on("pageerror", lambda error: broke.append(str(error)))
        await _open(page, "Deep")
        await page.fill("#pr-name", "Deeper")
        Path("config.yaml").write_text(CONFIG.replace("  Deep:", "  Other:"))
        await page.evaluate("loadProfiles()")
        await expect(page.locator("#toast")).to_contain_text(
            "Deep was removed somewhere else"
        )
        await expect(page.locator("#pr-name")).to_have_count(0)
        await expect(_row(page, "Other")).to_be_visible()
        assert broke == []
