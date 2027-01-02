"""Picking a model profile where the owner chats, in a real browser against a live
daemon: only the model is faked."""

import os
import re
from pathlib import Path
from typing import Literal

import pytest
import yaml
from playwright.async_api import Browser, Locator, Page, ViewportSize, expect

from chief.persistence.session_dirs import session_dir
from chief.persistence.session_files import SETTINGS_FILE
from chief.provider.base import ProviderError
from tests.boot.browser import login, open_settings
from tests.boot.test_e2e_permission_groups import DESKTOP
from tests.boot.test_e2e_profiles import _open, _profiles, _Rig
from tests.boot.test_e2e_squads import browser
from tests.boot.test_settings_panel import PHONE, SPILLING
from tests.fakes import text_turn

__all__ = ["browser"]  # fixture

pytestmark = [
    pytest.mark.browser,
    pytest.mark.timeout(120),
    pytest.mark.asyncio(loop_scope="module"),  # the loop its Chromium runs on
]

#: Keeps little word for word, so a short chat already has something to fold.
FOLDS = {
    "compaction_keep_chat": 1,
    "compaction_keep_recent": 1,
    "compaction_note_max_tokens": 100,
    "compaction_default_window": 1_000_000,
}


async def _go(page: Page, thread: str) -> None:
    """Choose a chat in the list, through its drawer where that is folded away."""
    if await page.locator("#menu").is_visible():
        await page.click("#menu")
    await page.locator(f'#buflist li[data-thread="{thread}"] .open').click()
    await expect(page.locator("#mbtn")).to_be_visible()


async def _panel(page: Page) -> Locator:
    await page.click("#policy-btn")
    await expect(page.locator("#cp-main")).to_be_visible()
    return page.locator("#cp-profile")


async def _say(rig: _Rig, text: str, reply: str, *first: str) -> int:
    """Send ``text``; return the model calls it took. ``first`` answers those before
    the reply's, such as a compaction's note."""
    before = len(rig.provider.models)
    rig.provider.then(*(text_turn(t) for t in (*first, reply)))
    await rig.page.fill("#input", text)
    await rig.page.press("#input", "Enter")
    await expect(rig.page.get_by_text(reply, exact=True)).to_be_visible()
    await expect(rig.page.locator("#working")).to_be_hidden()
    return len(rig.provider.models) - before


def _asked(rig: _Rig) -> tuple[str, str | None]:
    return rig.provider.models[-1], rig.provider.samplings[-1].effort


def _stored(thread: str) -> dict[str, object]:
    path = session_dir(thread) / SETTINGS_FILE
    return dict(yaml.safe_load(path.read_text()) or {})


async def test_a_profile_made_in_settings_and_picked_in_a_chat_runs_its_turns(
    tmp_path: Path, sock_path: Path, browser: Browser
) -> None:
    async with _profiles(
        tmp_path, sock_path, browser, DESKTOP, "light", **FOLDS
    ) as rig:
        page = rig.page
        await page.click("#pr-new")
        await page.fill("#pr-name", "Cheap")
        await page.fill("#pr-model", "big")
        await page.get_by_label("low", exact=True).check()
        await page.fill("#pr-limit", "40k")
        await page.click("#pr-save")
        await expect(page.locator("#toast")).to_contain_text("next reply")

        await _go(page, "web:Research")
        pick = await _panel(page)
        await pick.select_option(label="Cheap")
        await expect(page.locator("#mbtn")).to_contain_text("Cheap, low effort")
        assert _stored("web:Research")["profile"] == "Cheap"
        assert await _say(rig, "hello", "first reply") == 1
        assert _asked(rig) == ("big", "low")

        await open_settings(page)
        await _open(page, "Cheap")
        await page.locator("#pr-table").get_by_label("xhigh").check()
        await page.click("#pr-save")
        await expect(page.locator("#toast")).to_contain_text("next reply")
        await _go(page, "web:Research")
        assert await _say(rig, "again", "second reply") == 1
        assert _asked(rig) == ("big", "xhigh")

        long = "word " * 20_000  # about 25k tokens: two pass the profile's 40k
        assert await _say(rig, long, "third reply") == 1
        assert await _say(rig, long, "fourth reply") == 1
        await expect(page.locator("#rbtn")).to_contain_text("0% room left")
        # Past the threshold, so the next turn folds the chat before it answers.
        assert await _say(rig, "and now", "fifth reply", "the note") == 2
        assert _asked(rig) == ("big", "xhigh")

        before = len(rig.provider.models)
        rig.provider.then(
            ProviderError("HTTP 400: prompt is too long: 2000000 tokens"),
            text_turn("a shorter note"),
            text_turn("recovered"),
        )
        await page.fill("#input", "one more")
        await page.press("#input", "Enter")
        await expect(page.get_by_text("recovered", exact=True)).to_be_visible()
        # Refused, folded, sent once more.
        assert len(rig.provider.models) - before == 3


async def test_a_value_changed_in_a_chat_is_marked_and_undone(
    tmp_path: Path, sock_path: Path, browser: Browser
) -> None:
    async with _profiles(tmp_path, sock_path, browser) as rig:
        page = rig.page
        await _go(page, "web:Errands")  # on Deep, with an effort of its own
        pick = await _panel(page)
        line = page.locator("#cp-profile-here")
        effort = page.locator("#cp-effort")
        dotted = page.locator("#cp-main label.changed")
        await expect(pick).to_have_value("profile:Deep")
        await expect(line).to_contain_text("Deep, effort changed here")
        await expect(dotted).to_have_text(re.compile("^Effort"))
        await expect(page.locator("#cp-window")).to_have_text("of 1M")
        await expect(page.locator("#cp-limit")).to_have_attribute("placeholder", "500k")
        await expect(page.locator("#mbtn")).to_contain_text("Deep, changed here")

        await line.get_by_role("button", name="Undo").click()
        await expect(line).to_be_hidden()
        await expect(dotted).to_have_count(0)
        await expect(effort).to_have_value("")
        await expect(effort.locator("option").first).to_have_text(
            "The profile\u2019s (high)"
        )
        await expect(pick).to_be_focused()
        await expect(page.locator("#mbtn")).to_contain_text("Deep, high effort")
        assert _stored("web:Errands") == {"profile": "Deep"}

        await effort.select_option("low")
        await expect(line).to_contain_text("Deep, effort changed here")
        await pick.select_option(label="Everyday")
        await expect(line).to_be_hidden()
        await expect(effort).to_have_value("")
        assert _stored("web:Errands") == {"profile": "Everyday"}

        # Nothing is saved until the other model is chosen.
        await pick.select_option("other")
        await expect(line).to_have_text("Only this chat. No profile changes.")
        model = page.locator("#cp-model")
        await expect(model.locator("option:checked")).to_have_text("Choose a model")
        assert _stored("web:Errands") == {"profile": "Everyday"}
        await model.select_option("small")
        await expect(page.locator("#mbtn")).to_contain_text("This chat only")
        await expect(pick).to_have_value("other")
        assert _stored("web:Errands") == {"model": "small"}
        link = page.locator("#cp-edit-profile")
        await expect(link).to_have_text("Profiles in Settings")

        await pick.select_option("")
        await expect(page.locator("#mbtn")).to_contain_text("Default (Everyday)")
        assert _stored("web:Errands") == {}


async def test_the_message_box_offers_the_same_and_follows_other_changes(
    tmp_path: Path, sock_path: Path, browser: Browser
) -> None:
    async with _profiles(tmp_path, sock_path, browser) as rig:
        page = rig.page
        await _go(page, "web:Research")
        pick = await _panel(page)
        button = page.locator("#mbtn")
        await button.click()
        menu = page.get_by_role("dialog", name="Model and effort")
        box = menu.get_by_role("combobox", name="Profile")
        await expect(box.locator("option")).to_have_text(
            await pick.locator("option").all_inner_texts()
        )
        await box.select_option(label="Deep")
        await expect(button).to_contain_text("Deep, high effort")
        await expect(pick).to_have_value("profile:Deep")
        await expect(box).to_be_focused()

        await box.select_option("other")
        await expect(menu.get_by_role("radio", name="small")).not_to_be_checked()
        await menu.get_by_role("radio", name="small").check()
        await expect(button).to_contain_text("This chat only")
        await expect(box).to_have_value("other")
        await page.keyboard.press("Escape")

        # By command, and from another tab.
        await _say_command(page, "/model Deep")
        await expect(button).to_contain_text("Deep, high effort")
        await expect(pick).to_have_value("profile:Deep")
        await _say_command(page, "/autocompact 60k")
        await expect(page.locator("#cp-profile-here")).to_contain_text(
            "Deep, shortening size changed here"
        )
        await expect(button).to_contain_text("Deep, changed here")
        other = await browser.new_page(viewport=DESKTOP)
        await login(other, rig.base)
        await _go(other, "web:Research")
        await (await _panel(other)).select_option(label="Everyday")
        await expect(pick).to_have_value("profile:Everyday")
        await expect(button).to_contain_text("Everyday, medium effort")
        await other.close()


async def _say_command(page: Page, command: str) -> None:
    await page.fill("#input", command)
    await page.press("#input", "Enter")
    await expect(page.locator("#input")).to_have_value("")


@pytest.mark.parametrize("where", ["panel", "menu"])
async def test_keys_passing_over_profiles_save_nothing_until_enter_or_leaving(
    tmp_path: Path, sock_path: Path, browser: Browser, where: str
) -> None:
    async with _profiles(tmp_path, sock_path, browser) as rig:
        page = rig.page
        await _go(page, "web:Errands")  # on Deep, with an effort of its own
        saved: list[str] = []
        page.on(
            "request",
            lambda r: saved.append(r.url) if "/settings/profile" in r.url else None,
        )
        if where == "panel":
            box = await _panel(page)
        else:
            await page.click("#mbtn")
            box = page.locator("#mm").get_by_role("combobox", name="Profile")
        await expect(box).to_have_value("profile:Deep")
        await box.focus()

        # Down to "Other model\u2026", up to the default, and back where it was.
        for key in ["ArrowDown", "ArrowUp", "ArrowUp", "ArrowUp", "ArrowDown"]:
            await page.keyboard.press(key)
        await expect(box).to_have_value("profile:Everyday")
        await page.keyboard.press("ArrowDown")
        await page.keyboard.press("Tab")
        await expect(box).not_to_be_focused()
        assert saved == []
        assert _stored("web:Errands") == {"profile": "Deep", "effort": "low"}

        await box.focus()
        await page.keyboard.press("ArrowUp")
        assert saved == []
        await page.keyboard.press("Enter")
        await expect(page.locator("#mbtn")).to_contain_text("Everyday, medium")
        await expect(box).to_be_focused()
        assert _stored("web:Errands") == {"profile": "Everyday"}
        # The panel has read the saved choice too.
        await expect(page.locator("#cp-profile-here")).to_be_hidden()

        await page.keyboard.press("ArrowDown")
        await page.keyboard.press("Tab")
        await expect(page.locator("#mbtn")).to_contain_text("Deep, high effort")
        assert len(saved) == 2


async def test_tabbing_off_other_model_lands_on_the_models(
    tmp_path: Path, sock_path: Path, browser: Browser
) -> None:
    async with _profiles(tmp_path, sock_path, browser) as rig:
        page = rig.page
        await _go(page, "web:Errands")  # on Deep, with an effort of its own
        await page.click("#mbtn")
        menu = page.locator("#mm")
        box = menu.get_by_role("combobox", name="Profile")
        await expect(box).to_be_focused()
        await page.keyboard.press("ArrowDown")
        await expect(box).to_have_value("other")
        await page.keyboard.press("Tab")

        await expect(menu.locator(".mm-row").get_by_text("From Deep")).to_have_count(0)
        first = menu.locator('input[name="mm-model"]').first
        await expect(first).to_be_focused()
        await expect(first).not_to_be_checked()
        assert _stored("web:Errands") == {"profile": "Deep", "effort": "low"}

        model = await first.input_value()
        await page.keyboard.press("Space")
        await expect(page.locator("#mbtn")).to_contain_text("This chat only")
        assert _stored("web:Errands") == {"model": model}


#: The message box's menu is a popover, outside what the panel's check looks at.
MENU_SPILLING = SPILLING.replace("#topbar *, #chat-panel *", "#mm *")


@pytest.mark.parametrize("size", [DESKTOP, PHONE], ids=["desktop", "phone"])
@pytest.mark.parametrize("theme", ["light", "dark"])
async def test_the_picker_fits_and_is_drawn(
    tmp_path: Path,
    sock_path: Path,
    browser: Browser,
    size: ViewportSize,
    theme: Literal["light", "dark"],
) -> None:
    async with _profiles(tmp_path, sock_path, browser, size, theme) as rig:
        page = rig.page
        shots = os.environ.get("CHIEF_SHOTS")
        await _go(page, "web:Errands")
        await expect(await _panel(page)).to_have_value("profile:Deep")
        await page.locator("#cp-profile").scroll_into_view_if_needed()
        assert await page.evaluate(SPILLING) == []
        if shots:
            name = f"picker-panel-{size['width']}-{theme}.png"
            await page.screenshot(path=f"{shots}/{name}", animations="disabled")

        await page.keyboard.press("Escape")
        await page.click("#mbtn")
        await expect(page.locator("#mm select")).to_be_focused()
        assert await page.evaluate(MENU_SPILLING) == []
        if shots:
            name = f"picker-menu-{size['width']}-{theme}.png"
            await page.screenshot(path=f"{shots}/{name}", animations="disabled")


@pytest.mark.parametrize("size", [DESKTOP, PHONE])
async def test_by_keyboard_the_link_lands_on_the_profiles_open_row(
    tmp_path: Path, sock_path: Path, browser: Browser, size: dict[str, int]
) -> None:
    async with _profiles(tmp_path, sock_path, browser, size) as rig:  # type: ignore[arg-type]
        page = rig.page
        await _go(page, "web:Errands")
        pick = await _panel(page)
        await expect(pick).to_have_value("profile:Deep")
        undo = page.locator("#cp-profile-here button")
        await undo.focus()
        await page.keyboard.press("Enter")
        await expect(pick).to_be_focused()

        link = page.get_by_role("button", name="Edit Deep in Settings")
        await link.focus()
        await page.keyboard.press("Enter")
        row = page.get_by_role("button", name="Deep", exact=True)
        await expect(row).to_have_attribute("aria-expanded", "true")
        await expect(row).to_be_focused()
        await expect(row).to_be_in_viewport()
        await expect(page.locator("#pr-name")).to_have_value("Deep")


async def test_the_blank_effort_names_the_profile_that_sets_it(
    tmp_path: Path, sock_path: Path, browser: Browser
) -> None:
    async with _profiles(tmp_path, sock_path, browser) as rig:
        page = rig.page
        blank = page.locator("#mm .set-state").first
        for thread, said in (
            ("web:Errands", "From Deep"),
            ("web:Research", "Default"),
        ):
            await _go(page, thread)
            await page.click("#mbtn")
            await expect(blank).to_have_text(said)
            await page.keyboard.press("Escape")
