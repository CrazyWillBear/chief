"""The Settings page's Soul and global Instructions, in a real browser.

The real page saves the real files, and the next message's prompt carries them. Only
the model is stubbed. Opt-in: marked ``browser`` like the cockpit tests.
"""

from collections.abc import AsyncIterator
from pathlib import Path

import pytest
import pytest_asyncio
from playwright.async_api import (
    Browser,
    Dialog,
    Locator,
    Page,
    Route,
    expect,
)

from chief.agent.prompt import INSTRUCTIONS_PATH, SOUL_PATH
from tests.boot.browser import live_config, open_settings, serving, wait_for
from tests.boot.test_e2e_squads import browser, signed_in
from tests.fakes import FakeProvider, text_turn

__all__ = ["browser"]  # fixture

pytestmark = [
    pytest.mark.browser,
    pytest.mark.timeout(120),
    pytest.mark.asyncio(loop_scope="module"),  # the loop its Chromium runs on
]

Live = tuple[Page, FakeProvider]


@pytest_asyncio.fixture(loop_scope="module")
async def live(
    tmp_path: Path,
    sock_path: Path,
    browser: Browser,
    monkeypatch: pytest.MonkeyPatch,
) -> AsyncIterator[Live]:
    monkeypatch.chdir(tmp_path)
    provider = FakeProvider([text_turn("heard")])
    async with serving(live_config(tmp_path, sock_path), provider) as (_, base):
        SOUL_PATH.unlink()  # boot made both
        INSTRUCTIONS_PATH.write_text("")
        page = await signed_in(browser, base)
        yield page, provider
        await page.close()


async def _open(page: Page) -> None:
    await open_settings(page)
    await page.get_by_role("tab", name="Personality & instructions").click()
    await expect(page.locator("#pf-soul")).to_be_editable()


def _save(page: Page, name: str) -> Locator:
    return page.locator(f"#pf-{name}-form").get_by_role("button", name="Save")


async def test_each_box_saves_its_file_and_the_next_prompt_has_it(
    live: Live,
) -> None:
    page, provider = live
    await _open(page)
    for name in ("soul", "instructions"):
        await expect(page.locator(f"#pf-{name}")).to_have_value("")
        await expect(_save(page, name)).to_be_disabled()
    await page.fill("#pf-soul", "SOUL683 be dry.")
    await page.fill("#pf-instructions", "ORDERS683 be brief.")

    await _save(page, "soul").click()

    await expect(_save(page, "soul")).to_be_disabled()
    await expect(page.locator("#pf-soul")).to_have_value("SOUL683 be dry.")
    assert SOUL_PATH.read_text() == "SOUL683 be dry.\n"
    # saving one box leaves the other's unsaved text, and its file, alone
    await expect(page.locator("#pf-instructions")).to_have_value("ORDERS683 be brief.")
    await expect(page.locator("#pf-instructions-count")).to_contain_text("Not saved")
    assert INSTRUCTIONS_PATH.read_text() == ""

    await _save(page, "instructions").click()
    await expect(_save(page, "instructions")).to_be_disabled()
    assert INSTRUCTIONS_PATH.read_text() == "ORDERS683 be brief.\n"

    await page.locator("#buflist li .open").first.click()
    await page.fill("#input", "hello")
    await page.press("#input", "Enter")
    await expect(page.locator(".msg.chief", has_text="heard")).to_be_visible()
    system = str(provider.calls[-1][0])
    assert "SOUL683 be dry." in system and "ORDERS683 be brief." in system


async def test_a_file_changed_since_it_was_opened_is_not_overwritten(
    live: Live,
) -> None:
    page, _ = live
    await _open(page)
    await page.fill("#pf-instructions", "my words")
    INSTRUCTIONS_PATH.write_text("somebody else's\n")

    await _save(page, "instructions").click()

    await expect(page.locator("#toast")).to_contain_text("Not saved")
    await expect(page.locator("#pf-instructions-problem")).to_contain_text(
        "The file changed"
    )
    await expect(page.locator("#pf-instructions")).to_have_value("my words")
    assert INSTRUCTIONS_PATH.read_text() == "somebody else's\n"

    await page.locator("#pf-instructions-discard").click()
    await expect(page.locator("#pf-instructions")).to_have_value("somebody else's")
    await expect(page.locator("#pf-instructions-problem")).to_be_hidden()


async def test_leaving_with_unsaved_text_warns_first(live: Live) -> None:
    page, _ = live
    await _open(page)
    await page.fill("#pf-soul", "half written")
    asked: list[str] = []
    stay = True

    async def answer(dialog: Dialog) -> None:
        asked.append(dialog.message)
        await (dialog.dismiss() if stay else dialog.accept())

    page.on("dialog", answer)
    held = "() => !dispatchEvent(new Event('beforeunload', {cancelable: true}))"
    assert await page.evaluate(held)
    chat = page.locator("#buflist li .open").first

    await chat.click()
    await expect(page.locator("#pf-soul")).to_have_value("half written")
    assert "without saving" in asked[0]

    stay = False
    await chat.click()
    await expect(page.locator("#settingspage")).to_be_hidden()
    assert not await page.evaluate(held)
    await _open(page)
    await expect(page.locator("#pf-soul")).to_have_value("")
    assert not SOUL_PATH.exists()


async def test_deleting_the_chat_behind_settings_leaves_unsaved_text_alone(
    live: Live,
) -> None:
    page, _ = live
    await page.evaluate("postJSON('/send', {thread: 'web:other', text: 'hi'})")
    await expect(page.locator("#buflist")).to_contain_text("other")
    await page.evaluate("loadSessions().then(() => switchTo('web:other'))")
    await _open(page)
    await page.fill("#pf-soul", "half written")
    asked: list[str] = []

    async def answer(dialog: Dialog) -> None:
        asked.append(dialog.message)
        await dialog.accept()

    page.on("dialog", answer)
    await page.evaluate("eraseChat('web:other', [], false)")

    await expect(page.locator("#buflist")).not_to_contain_text("other")
    await expect(page.locator("#pf-soul")).to_have_value("half written")
    assert not asked


async def test_a_save_is_the_files_text_before_it_is_read_again(live: Live) -> None:
    page, _ = live
    await _open(page)
    await page.fill("#pf-soul", "first")

    async def no_reading(route: Route) -> None:
        if route.request.method == "GET":
            await route.abort()
        else:
            await route.continue_()

    await page.route("**/prompt-files", no_reading)
    await _save(page, "soul").click()
    await expect(page.locator("#toast")).to_contain_text("Couldn\u2019t load")
    await expect(_save(page, "soul")).to_be_disabled()
    await page.fill("#pf-soul", "second")
    await expect(page.locator("#pf-soul-problem")).to_be_hidden()

    await _save(page, "soul").click()

    await wait_for(lambda: SOUL_PATH.read_text() == "second\n")
