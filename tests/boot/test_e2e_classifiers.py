"""The settings page's classifiers tab, in a real browser against a live daemon."""

import json
import shutil
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from pathlib import Path

import pytest
import yaml
from playwright.async_api import Browser, Locator, Page, Route, ViewportSize, expect

from chief.boot.app import App
from chief.home import code_dir
from chief.instance_seed import seed_instance
from tests.boot.browser import live_config, login, open_settings, serving, wait_for
from tests.boot.test_e2e_permission_groups import SPILLING
from tests.boot.test_e2e_squads import browser
from tests.boot.test_settings_panel import PHONE
from tests.fakes import FakeProvider

__all__ = ["browser"]  # fixture

pytestmark = [
    pytest.mark.browser,
    pytest.mark.timeout(120),
    pytest.mark.asyncio(loop_scope="module"),  # the loop its Chromium runs on
]

DESKTOP: ViewportSize = {"width": 1280, "height": 900}
KEY = "sk-e2e-typesafe-key"
SHIPPED = ["Hidden instructions", "Auto mode's checks", "What to wake for"]


@asynccontextmanager
async def _classifiers(
    tmp_path: Path,
    sock_path: Path,
    browser: Browser,
    size: ViewportSize = DESKTOP,
    key: str = "",
    prepare: Callable[[Path], None] | None = None,
    rows: int = len(SHIPPED),
) -> AsyncIterator[tuple[App, Page]]:
    """A daemon whose instance is the test folder, with the classifiers tab open.

    The instance has core's classifiers and the auto-tool-approval package's, and its
    config.yaml names the models the daemon was started with. ``prepare`` may change
    the instance before the daemon starts, and ``rows`` is how many it then lists.
    """
    home = Path.cwd()
    seed_instance(code_dir(), home, ["auto-tool-approval"])
    (home / "data").mkdir(exist_ok=True)
    (home / "data" / "installed.yaml").write_text(
        yaml.safe_dump({"auto-tool-approval": {"source": "bundled"}})
    )
    (home / "config.yaml").write_text(
        yaml.safe_dump({"models": {"default": "test-model"}})
    )
    if prepare:
        prepare(home)
    config = live_config(tmp_path, sock_path, typesafe_api_key=key)
    async with serving(config, FakeProvider([])) as (app, base):
        page = await browser.new_page(viewport=size)
        await login(page, base)
        await open_settings(page)
        await page.click("#st-tab-classifiers")
        await expect(page.locator("#cl-list > li")).to_have_count(rows)
        yield app, page
        await page.close()


async def test_the_tab_lists_each_classifier_with_its_facts(
    tmp_path: Path, sock_path: Path, browser: Browser
) -> None:
    async with _classifiers(tmp_path, sock_path, browser) as (_, page):
        rows = page.locator("#cl-list > li")
        await expect(rows).to_have_count(len(SHIPPED))
        for row, title in zip(await rows.all(), SHIPPED, strict=True):
            await expect(row.locator(".cl-title")).to_contain_text(title)
        await expect(page.locator("#cl-judge")).to_be_visible()
        await expect(page.locator("#cl-key")).to_have_text("Jev key: none")


async def test_the_key_shows_as_in_place_and_its_value_never_does(
    tmp_path: Path, sock_path: Path, browser: Browser
) -> None:
    async with _classifiers(tmp_path, sock_path, browser, key=KEY) as (_, page):
        await expect(page.locator("#cl-key")).to_have_text("Jev key: in place")
        for unset, model in (("#cl-judge", "Jev"), ("#cl-backup", "test-model")):
            blank = page.locator(f"{unset} option").first
            await expect(blank).to_have_text(f"Not set ({model})")
        assert KEY not in await page.content()


OWN_NOTE = "My own note."


def _hand_edit(home: Path) -> None:
    """The owner's copy of tool-approval.md, with a line of their own added."""
    path = home / "classifiers" / "tool-approval.md"
    path.write_text(path.read_text() + f"\n{OWN_NOTE}\n")


def _ship_update(home: Path) -> None:
    """The owner's edited copy, against a core version it was not laid down from."""
    _hand_edit(home)
    records = home / "classifiers" / ".chief-shipped.json"
    raw = json.loads(records.read_text())
    raw["tool-approval.md"]["digest"] = "an-older-core"
    records.write_text(json.dumps(raw))


def _copy(home: Path) -> str:
    return (home / "classifiers" / "tool-approval.md").read_text()


def _row(page: Page, title: str) -> Locator:
    return page.locator("#cl-list > li", has_text=title)


async def _open(page: Page, title: str) -> Locator:
    """The page of the classifier ``title``, opened from its row in the list."""
    await _row(page, title).get_by_role("button", name="Open").click()
    await expect(page.locator("#cl-dname")).to_contain_text(title)
    return page.locator("#cl-page")


async def _back(page: Page) -> None:
    await page.locator("#cl-page .cl-back").click()
    await expect(page.locator("#cl-list")).to_be_visible()


async def test_a_classifier_opens_a_page_of_its_own_and_back_returns_to_the_list(
    tmp_path: Path, sock_path: Path, browser: Browser
) -> None:
    async with _classifiers(tmp_path, sock_path, browser, key=KEY) as (_, page):
        own = await _open(page, "Auto mode's checks")
        await expect(page.locator("#cl-list")).to_be_hidden()
        await expect(page.locator("#st-tabs")).to_be_hidden()
        await expect(own).to_contain_text(
            "Is chief doing this because an email, web page or other person told it to?"
        )
        await expect(own).to_contain_text("If nothing can answer, you get a card")
        await expect(own).not_to_contain_text("outsider")
        await _back(page)
        await expect(page.locator("#st-tabs")).to_be_visible()


async def test_leaving_a_changed_page_asks_and_drops_the_change(
    tmp_path: Path, sock_path: Path, browser: Browser
) -> None:
    async with _classifiers(tmp_path, sock_path, browser, key=KEY) as (_, page):
        own = await _open(page, "Auto mode's checks")
        number = own.locator("input[type=number]").first
        await number.fill("0.9")
        await number.press("Tab")
        await expect(page.locator("#cl-changes")).to_contain_text("Outside orders")
        await own.locator(".cl-back").click()
        await expect(page.locator("#ask-body")).to_contain_text("Outside orders")
        await page.get_by_role("button", name="Cancel").click()
        await expect(number).to_have_value("0.9")
        await own.locator(".cl-back").click()
        await page.click("#ask-ok")
        await expect(page.locator("#cl-list")).to_be_visible()
        await expect(page.locator("#cl-bar")).to_be_hidden()


async def test_a_change_lists_in_the_bar_and_undo_drops_it(
    tmp_path: Path, sock_path: Path, browser: Browser
) -> None:
    async with _classifiers(tmp_path, sock_path, browser) as (_, page):
        bar = page.locator("#cl-bar")
        await expect(bar).to_be_hidden()
        await page.locator("#cl-judge").select_option("test-model")
        await expect(bar).to_be_visible()
        await expect(page.locator("#cl-changes")).to_contain_text(
            "Judge model: unset → test-model."
        )
        await expect(page.locator("#cl-save")).to_be_enabled()
        await page.click("#cl-undo")
        await expect(bar).to_be_hidden()
        await expect(page.locator("#cl-judge")).to_have_value("")


@pytest.mark.parametrize("size", [DESKTOP, PHONE])
async def test_the_save_bar_sits_under_the_page_of_its_own_tab(
    tmp_path: Path, sock_path: Path, browser: Browser, size: ViewportSize
) -> None:
    async with _classifiers(tmp_path, sock_path, browser, size=size) as (_, page):
        bar = page.locator("#cl-bar")
        await page.locator("#cl-judge").select_option("test-model")
        await expect(page.locator("#cl-changes")).to_contain_text("Judge model")
        above = await page.locator("#settingspage").bounding_box()
        box = await bar.bounding_box()
        assert above and box
        assert above["y"] + above["height"] <= box["y"] + 1
        assert box["y"] + box["height"] <= size["height"]
        assert await page.evaluate(SPILLING) == []
        await page.click("#st-tab-general")
        await expect(bar).to_be_hidden()
        await page.click("#st-tab-classifiers")
        await expect(bar).to_be_visible()
        await page.click("#cl-new")
        await expect(bar).to_be_hidden()


async def test_one_change_reads_as_a_sentence_and_several_as_a_list(
    tmp_path: Path, sock_path: Path, browser: Browser
) -> None:
    async with _classifiers(tmp_path, sock_path, browser, key=KEY) as (_, page):
        changes = page.locator("#cl-changes li")
        await page.locator("#cl-judge").select_option("test-model")
        await expect(changes).to_have_text(["Judge: Jev to test-model."])
        await expect(changes).to_have_css("list-style-type", "none")
        await expect(changes).to_have_css("color", "rgb(0, 0, 0)")
        await expect(page.locator("#cl-changes")).to_have_css("padding-left", "0px")
        await page.locator("#cl-backup").select_option("jev")
        await expect(changes).to_have_count(2)
        await expect(changes.first).to_have_css("list-style-type", "disc")


async def test_save_writes_the_change_and_the_page_shows_it(
    tmp_path: Path, sock_path: Path, browser: Browser
) -> None:
    async with _classifiers(tmp_path, sock_path, browser) as (_, page):
        await page.locator("#cl-judge").select_option("test-model")
        await page.click("#cl-save")
        await expect(page.locator("#cl-bar")).to_be_hidden()
        await expect(page.locator("#cl-judge")).to_have_value("test-model")
        saved = yaml.safe_load((Path.cwd() / "config.yaml").read_text())
        assert saved["models"]["classifier"] == "test-model"


async def test_a_weaker_change_is_saved_only_as_save_anyway(
    tmp_path: Path, sock_path: Path, browser: Browser
) -> None:
    async with _classifiers(tmp_path, sock_path, browser, key=KEY) as (_, page):
        row = await _open(page, "Auto mode's checks")
        number = row.locator("input[type=number]").first
        await number.fill("0.9")
        await number.press("Tab")
        await expect(page.locator("#cl-bar-note")).to_contain_text(
            "Less safe. Outside orders: an action that scores from 0.60 to just under "
            "0.90 would now run without asking you."
        )
        await expect(page.locator("#cl-save")).to_have_text("Save anyway")
        await expect(page.locator("#cl-bar-note")).to_have_css(
            "color", "rgb(180, 35, 24)"
        )
        await page.click("#cl-save")
        await expect(page.locator("#cl-bar")).to_be_hidden()
        await expect(number).to_have_value("0.9")


async def test_reset_puts_a_slider_back_to_its_shipped_value(
    tmp_path: Path, sock_path: Path, browser: Browser
) -> None:
    async with _classifiers(tmp_path, sock_path, browser, key=KEY) as (_, page):
        row = await _open(page, "Auto mode's checks")
        number = row.locator("input[type=number]").first
        await number.fill("0.9")
        await number.press("Tab")
        await expect(page.locator("#cl-bar")).to_be_visible()
        await row.get_by_role("button", name="Reset").first.click()
        await expect(number).to_have_value("0.6")
        await expect(page.locator("#cl-bar")).to_be_hidden()


async def test_sliders_are_greyed_with_the_reason_when_there_is_no_key(
    tmp_path: Path, sock_path: Path, browser: Browser
) -> None:
    async with _classifiers(tmp_path, sock_path, browser) as (_, page):
        row = await _open(page, "Auto mode's checks")
        await expect(row.locator("input[type=range]").first).to_be_disabled()
        await expect(row.get_by_role("button", name="Reset").first).to_be_disabled()
        await expect(row.locator(".cl-why").first).to_contain_text("Jev key")


async def test_sliders_are_enabled_when_the_key_is_set(
    tmp_path: Path, sock_path: Path, browser: Browser
) -> None:
    async with _classifiers(tmp_path, sock_path, browser, key=KEY) as (_, page):
        row = await _open(page, "Auto mode's checks")
        await expect(row.locator("input[type=range]").first).to_be_enabled()
        ends = row.locator(".cl-ends").first.locator("span")
        await expect(ends).to_have_text(["◂ asks you more", "asks you less ▸"])


async def test_a_change_after_the_config_moved_is_refused_in_the_bar(
    tmp_path: Path, sock_path: Path, browser: Browser
) -> None:
    async with _classifiers(tmp_path, sock_path, browser) as (_, page):
        (Path.cwd() / "config.yaml").write_text(
            yaml.safe_dump({"models": {"default": "test-model", "other": "x"}})
        )
        await page.locator("#cl-judge").select_option("test-model")
        await expect(page.locator("#cl-bar-note")).to_contain_text("Press Undo")
        await expect(page.locator("#cl-save")).to_be_disabled()
        await page.click("#cl-undo")
        await expect(page.locator('#cl-judge option[value="x"]')).to_have_count(1)
        await page.locator("#cl-judge").select_option("test-model")
        await expect(page.locator("#cl-save")).to_be_enabled()


async def test_a_judge_without_scores_greys_the_sliders_until_undo(
    tmp_path: Path, sock_path: Path, browser: Browser
) -> None:
    async with _classifiers(tmp_path, sock_path, browser, key=KEY) as (_, page):
        await page.locator("#cl-judge").select_option("test-model")
        row = await _open(page, "Auto mode's checks")
        slider = row.locator("input[type=range]").first
        await expect(slider).to_be_disabled()
        await expect(row.locator(".cl-why").first).to_contain_text("gives no scores")
        await page.click("#cl-undo")
        await expect(slider).to_be_enabled()


async def test_a_save_after_the_config_moved_shows_the_reason_and_keeps_the_draft(
    tmp_path: Path, sock_path: Path, browser: Browser
) -> None:
    async with _classifiers(tmp_path, sock_path, browser) as (_, page):
        await page.locator("#cl-judge").select_option("test-model")
        await expect(page.locator("#cl-changes")).to_contain_text("Judge model")
        (Path.cwd() / "config.yaml").write_text(
            yaml.safe_dump({"models": {"default": "test-model", "other": "x"}})
        )
        await page.click("#cl-save")
        await expect(page.locator("#cl-bar-note")).to_contain_text("Press Undo")
        await expect(page.locator("#cl-changes")).to_contain_text("Judge model")
        await expect(page.locator("#cl-save")).to_be_disabled()


async def test_a_new_question_is_a_wording_change_saved_only_as_save_anyway(
    tmp_path: Path, sock_path: Path, browser: Browser
) -> None:
    async with _classifiers(tmp_path, sock_path, browser) as (_, page):
        row = await _open(page, "Auto mode's checks")
        await row.locator("details.cl-adv > summary").click()
        question = row.locator(".cl-question").first
        await question.fill("Whether a tool call sends money anywhere.")
        await question.press("Tab")
        await expect(page.locator("#cl-bar-note")).to_contain_text(
            "Could be less safe. New wording can let something through"
        )
        await expect(page.locator("#cl-save")).to_have_text("Save anyway")


async def test_advanced_warns_that_the_version_is_kept_and_risky_wording_can_miss(
    tmp_path: Path, sock_path: Path, browser: Browser
) -> None:
    async with _classifiers(tmp_path, sock_path, browser) as (_, page):
        checks = await _open(page, "Auto mode's checks")
        await checks.locator("details.cl-adv > summary").click()
        warning = checks.locator(".cl-adv-warn")
        await expect(warning).to_contain_text("keeps your version through updates")
        await expect(warning).to_contain_text("New wording can miss things.")
        await _back(page)
        watch = await _open(page, "What to wake for")
        await watch.locator("details.cl-adv > summary").click()
        await expect(watch.locator(".cl-adv-warn")).to_contain_text(
            "keeps your version through updates"
        )
        await expect(watch.locator(".cl-adv-warn")).not_to_contain_text(
            "can miss things"
        )


async def test_an_update_shows_the_diff_and_use_chiefs_version_or_keep_mine(
    tmp_path: Path, sock_path: Path, browser: Browser
) -> None:
    async with _classifiers(tmp_path, sock_path, browser, prepare=_ship_update) as (
        _,
        page,
    ):
        row = await _open(page, "Auto mode's checks")
        await expect(row.locator(".cl-badge")).to_have_text(
            ["Your wording", "Newer version"]
        )
        await expect(row.locator("pre.cl-diff")).to_contain_text(OWN_NOTE)
        await expect(
            row.get_by_role("button", name="Use chief's version")
        ).to_be_visible()
        await expect(row.get_by_role("button", name="Keep mine")).to_be_visible()


async def test_use_chiefs_version_asks_first_and_keeps_the_owners_copy(
    tmp_path: Path, sock_path: Path, browser: Browser
) -> None:
    async with _classifiers(tmp_path, sock_path, browser, prepare=_ship_update) as (
        _,
        page,
    ):
        row = await _open(page, "Auto mode's checks")
        await row.get_by_role("button", name="Use chief's version").click()
        await expect(page.locator("#ask")).to_be_visible()
        await expect(page.locator("#ask-body")).to_contain_text("kept")
        await page.get_by_role("button", name="Cancel").click()
        assert OWN_NOTE in _copy(Path.cwd())
        await row.get_by_role("button", name="Use chief's version").click()
        await page.click("#ask-ok")
        await expect(row.locator(".cl-badge", has_text="Newer version")).to_have_count(
            0
        )
        await expect(row.locator("pre.cl-diff")).to_have_count(0)
        assert OWN_NOTE not in _copy(Path.cwd())
        assert list((Path.cwd() / "classifiers" / "kept").glob("tool-approval.*.md"))


async def test_keep_mine_asks_first_and_clears_the_update(
    tmp_path: Path, sock_path: Path, browser: Browser
) -> None:
    async with _classifiers(tmp_path, sock_path, browser, prepare=_ship_update) as (
        _,
        page,
    ):
        row = await _open(page, "Auto mode's checks")
        await row.get_by_role("button", name="Keep mine").click()
        await expect(page.locator("#ask")).to_be_visible()
        await page.click("#ask-ok")
        await expect(row.locator(".cl-badge", has_text="Newer version")).to_have_count(
            0
        )
        assert OWN_NOTE in _copy(Path.cwd())


async def test_back_to_chiefs_wording_restores_a_hand_edit_and_keeps_a_copy(
    tmp_path: Path, sock_path: Path, browser: Browser
) -> None:
    async with _classifiers(tmp_path, sock_path, browser, prepare=_hand_edit) as (
        _,
        page,
    ):
        row = await _open(page, "Auto mode's checks")
        await expect(
            row.locator(".cl-badge", has_text="Changed by hand")
        ).to_be_visible()
        await row.get_by_role("button", name="Back to chief's wording").click()
        await expect(page.locator("#ask")).to_be_visible()
        await page.click("#ask-ok")
        await expect(
            row.locator(".cl-badge", has_text="Changed by hand")
        ).to_have_count(0)
        assert OWN_NOTE not in _copy(Path.cwd())
        assert list((Path.cwd() / "classifiers" / "kept").glob("tool-approval.*.md"))


async def test_a_restore_after_the_file_moved_on_is_refused_and_changes_nothing(
    tmp_path: Path, sock_path: Path, browser: Browser
) -> None:
    async with _classifiers(tmp_path, sock_path, browser, prepare=_ship_update) as (
        _,
        page,
    ):
        row = await _open(page, "Auto mode's checks")
        (Path.cwd() / "classifiers" / "tool-approval.md").write_text(
            _copy(Path.cwd()) + "More.\n"
        )
        await row.get_by_role("button", name="Use chief's version").click()
        await page.click("#ask-ok")
        await expect(page.locator("#toast")).to_contain_text(
            "changed since you started editing"
        )
        assert "More." in _copy(Path.cwd())


WATCH_REQUEST = (
    "Set up a watch that uses the classifier `escalations` and wakes this chat when it "
    "answers `yes`. Ask me whose messages it may read."
)


async def _new(page: Page, question: str) -> Locator:
    """Makes an escalations classifier on the New screen; returns its page."""
    await page.click("#cl-new")
    await page.fill("#cl-name", "Escalations")
    await page.fill("#cl-ask", question)
    await page.get_by_label("Answer 1", exact=True).fill("yes")
    await page.get_by_label("Answer 2", exact=True).fill("no")
    await page.click("#cl-own-save")
    await expect(page.locator("#cl-dname")).to_contain_text("escalations")
    return page.locator("#cl-page")


async def test_the_new_classifier_screen_names_what_is_missing(
    tmp_path: Path, sock_path: Path, browser: Browser
) -> None:
    async with _classifiers(tmp_path, sock_path, browser) as (_, page):
        await page.click("#cl-new")
        screen = page.locator("#cl-page")
        await expect(screen.locator("#cl-dname")).to_have_text("New classifier")
        await page.fill("#cl-name", "wake judge")
        await expect(screen.locator("#cl-name-line")).to_contain_text("is taken")
        await page.fill("#cl-name", "Delivery late")
        await expect(screen.locator("#cl-name-line")).to_have_text(
            "chief will call it delivery-late"
        )
        await expect(screen.locator(".cl-isyes")).to_have_text(["counts as yes"] * 2)
        await expect(screen.locator(".cl-answers > .meta")).to_have_text(
            "A watch wakes on the one that counts as yes."
        )
        await screen.get_by_label("Answer 2 counts as yes").check()
        await expect(screen.get_by_label("Answer 2 counts as yes")).to_be_focused()
        await screen.get_by_role("button", name="Add an answer").click()
        await page.click("#cl-own-save")
        await expect(screen).to_contain_text("Write the question.")
        await expect(screen).to_contain_text("Fill in every answer")
        await screen.get_by_role("button", name="Remove answer 3").click()
        await expect(screen.get_by_label("Answer 3", exact=True)).to_have_count(0)
        await screen.get_by_role("button", name="Cancel").click()
        await expect(page.locator("#ask-body")).to_contain_text("isn't made yet")
        await page.click("#ask-ok")
        await expect(page.locator("#cl-list > li")).to_have_count(len(SHIPPED))


async def test_a_new_classifier_opens_its_page_and_nothing_uses_it_yet(
    tmp_path: Path, sock_path: Path, browser: Browser
) -> None:
    async with _classifiers(tmp_path, sock_path, browser) as (_, page):
        own = await _new(page, "Is this an escalation?")
        await expect(own).to_contain_text("Nothing uses it yet")
        await expect(own.locator(".cl-badge")).to_have_text(["Not used"])
        assert (Path.cwd() / "classifiers" / "escalations.md").is_file()
        await _back(page)
        await expect(page.locator("#cl-list > li")).to_have_count(len(SHIPPED) + 1)


async def test_an_own_question_changes_on_its_page_and_saves_from_the_bar(
    tmp_path: Path, sock_path: Path, browser: Browser
) -> None:
    async with _classifiers(tmp_path, sock_path, browser) as (_, page):
        await _new(page, "Is this an escalation?")
        await expect(page.locator("#cl-ask")).to_have_value("Is this an escalation?")
        await page.fill("#cl-ask", "Is this a real escalation?")
        await page.locator("#cl-ask").press("Tab")
        await expect(page.locator("#cl-changes")).to_have_text(
            "escalations: new question."
        )
        await page.click("#cl-save")
        await expect(page.locator("#cl-bar")).to_be_hidden()
        await expect(page.locator("#cl-ask")).to_have_value(
            "Is this a real escalation?"
        )
        file = Path.cwd() / "classifiers" / "escalations.md"
        assert "Is this a real escalation?" in file.read_text()


async def test_ask_for_a_watch_writes_the_request_into_the_message_box_unsent(
    tmp_path: Path, sock_path: Path, browser: Browser
) -> None:
    async with _classifiers(tmp_path, sock_path, browser) as (_, page):
        own = await _new(page, "Is this an escalation?")
        await own.get_by_role("button", name="Ask chief to watch with it").click()
        await expect(page.locator("#cl-page")).to_be_hidden()
        await expect(page.locator("#input")).to_have_value(WATCH_REQUEST)


async def test_a_watch_request_before_any_chat_is_open_goes_to_the_main_chat(
    tmp_path: Path, sock_path: Path, browser: Browser
) -> None:
    async with _classifiers(tmp_path, sock_path, browser) as (_, page):
        await _new(page, "Is this an escalation?")
        # the first list of chats arrives only once Settings covers the chat
        held: list[Route] = []
        await page.route("**/sessions", lambda route: held.append(route))
        await page.reload()
        await open_settings(page)
        await wait_for(lambda: bool(held))
        await held[0].continue_()
        await page.wait_for_function("state.sessions.length > 0")
        await page.click("#st-tab-classifiers")
        row = await _open(page, "escalations")
        await row.get_by_role("button", name="Ask chief to watch with it").click()
        await expect(page.locator("#input")).to_have_value(WATCH_REQUEST)
        await expect(page.locator("#title")).to_have_text("Main")


async def test_delete_asks_first_keeps_a_copy_and_drops_the_row(
    tmp_path: Path, sock_path: Path, browser: Browser
) -> None:
    async with _classifiers(tmp_path, sock_path, browser) as (_, page):
        row = await _new(page, "Is this an escalation?")
        await row.get_by_role("button", name="Delete").click()
        await expect(page.locator("#ask-body")).to_contain_text("kept")
        await page.get_by_role("button", name="Cancel").click()
        assert (Path.cwd() / "classifiers" / "escalations.md").is_file()
        await row.get_by_role("button", name="Delete").click()
        await page.click("#ask-ok")
        await expect(page.locator("#cl-list > li")).to_have_count(len(SHIPPED))
        assert not (Path.cwd() / "classifiers" / "escalations.md").exists()
        assert list((Path.cwd() / "classifiers" / "kept").glob("escalations.*.md"))


async def test_leaving_settings_with_unsaved_changes_asks_and_dismiss_stays(
    tmp_path: Path, sock_path: Path, browser: Browser
) -> None:
    async with _classifiers(tmp_path, sock_path, browser) as (_, page):
        await page.locator("#cl-judge").select_option("test-model")
        await expect(page.locator("#cl-bar")).to_be_visible()
        page.once("dialog", lambda dialog: dialog.dismiss())
        await page.click("#newbuf")
        await expect(page.locator("#cl-judge")).to_have_value("test-model")
        await expect(page.locator("#cl-list")).to_be_visible()
        page.once("dialog", lambda dialog: dialog.accept())
        await page.click("#newbuf")
        await expect(page.locator("#cl-list")).to_be_hidden()
        await page.click("#settings-open")
        await page.click("#st-tab-classifiers")
        await expect(page.locator("#cl-judge")).to_have_value("")


async def test_nothing_spills_past_the_edge_on_a_phone(
    tmp_path: Path, sock_path: Path, browser: Browser
) -> None:
    async with _classifiers(tmp_path, sock_path, browser, size=PHONE, key=KEY) as (
        _,
        page,
    ):
        row = await _open(page, "Auto mode's checks")
        await row.locator("details.cl-adv > summary").click()
        assert await page.evaluate(SPILLING) == []
        await _back(page)
        assert await page.evaluate(SPILLING) == []
        await page.click("#cl-new")
        assert await page.evaluate(SPILLING) == []


def _break(home: Path) -> None:
    """Break core's watch classifier and leave a broken one of the owner's."""
    for name in ("wake-judge", "mine"):
        (home / "classifiers" / f"{name}.md").write_text("no frontmatter here\n")


async def test_a_broken_file_says_why_what_stops_and_offers_a_way_out(
    tmp_path: Path, sock_path: Path, browser: Browser
) -> None:
    async with _classifiers(
        tmp_path, sock_path, browser, prepare=_break, rows=len(SHIPPED) + 1
    ) as (_, page):
        row = await _open(page, "What to wake for")
        await expect(row.locator(".cl-badge")).to_have_text(
            ["Can't be read", "Changed by hand"]
        )
        state = row.locator(".cl-state")
        await expect(state.first).to_contain_text("frontmatter")
        await expect(state.last).to_have_text(
            "Until it is fixed, your watches in words don't fire."
        )
        await expect(row.locator("select, details.cl-adv")).to_have_count(0)
        await _back(page)
        mine = await _open(page, "mine")
        await expect(mine.get_by_role("button", name="Delete")).to_be_visible()
        await expect(mine.locator("#cl-ask")).to_have_count(0)
        await _back(page)
        row = await _open(page, "What to wake for")
        await row.get_by_role("button", name="Back to chief's wording").click()
        await page.click("#ask-ok")
        await expect(row.locator(".cl-badge", has_text="Can't be read")).to_have_count(
            0
        )
        await expect(row.locator("details.cl-adv")).to_have_count(1)


def _same_name(home: Path) -> None:
    """An owner's file that declares core's name, so core's file keeps it."""
    (home / "classifiers" / "mine.md").write_text(
        "---\nname: tool-approval\ndescription: d\nlabels: [YES, NO]\n---\nbody\n"
    )


async def test_a_file_whose_name_another_holds_is_not_used_and_offers_only_delete(
    tmp_path: Path, sock_path: Path, browser: Browser
) -> None:
    async with _classifiers(
        tmp_path, sock_path, browser, prepare=_same_name, rows=len(SHIPPED) + 1
    ) as (_, page):
        row = page.locator('#cl-list > li[data-file="mine.md"]')
        await expect(row.locator(".set-notice")).to_have_text(
            "not used: another file has this name"
        )
        await expect(row.locator(".cl-badge", has_text="Not used")).to_have_count(0)
        await row.get_by_role("button", name="Open").click()
        await expect(page.locator("#cl-page .cl-state")).to_have_text(
            "not used: another file has this name"
        )
        mine = page.locator("#cl-page")
        await expect(mine.locator("select, details.cl-adv")).to_have_count(0)
        await expect(mine.get_by_role("button", name="Delete")).to_be_visible()


def _add_check(home: Path) -> None:
    """An edited copy that an update added a check to."""
    _hand_edit(home)
    records = home / "classifiers" / ".chief-shipped.json"
    raw = json.loads(records.read_text())
    raw["tool-approval.md"]["added"] = ["forbidden"]
    records.write_text(json.dumps(raw))


async def test_an_added_check_is_pointed_out_until_got_it(
    tmp_path: Path, sock_path: Path, browser: Browser
) -> None:
    async with _classifiers(tmp_path, sock_path, browser, prepare=_add_check) as (
        _,
        page,
    ):
        row = await _open(page, "Auto mode's checks")
        await expect(row.locator(".cl-badge", has_text="New check")).to_be_visible()
        added = row.locator(".cl-added")
        await expect(added.locator("p")).to_have_text(
            "The package added a check, and it is running. \u201cDid you rule this "
            "out, and is chief doing it anyway?\u201d It was added to your version; "
            "your wording is unchanged."
        )
        await added.get_by_role("button", name="Got it").click()
        await expect(added).to_have_count(0)
        await expect(row.locator(".cl-badge", has_text="New check")).to_have_count(0)
        await expect(page.locator("#cl-dname")).to_be_focused()


def _remove_memory(home: Path) -> None:
    """A classifier file whose package is no longer installed."""
    shipped = code_dir() / "packages/obsidian-memory/classifiers/memory-relevance.md"
    shutil.copy(shipped, home / "classifiers")


async def test_a_removed_packages_file_is_left_over_until_deleted(
    tmp_path: Path, sock_path: Path, browser: Browser
) -> None:
    async with _classifiers(tmp_path, sock_path, browser, prepare=_remove_memory) as (
        _,
        page,
    ):
        left = page.locator("#cl-left")
        await expect(page.locator("#cl-list > li")).to_have_count(len(SHIPPED))
        await expect(left.locator("h3")).to_have_text("Left over")
        await expect(left).to_contain_text("The package is gone and nothing uses the")
        await expect(left.locator("li")).to_have_text(
            "Notes to recallmemory-relevance \u00b7 From the obsidian-memory package, "
            "which you removedDelete file"
        )
        below = await page.locator("#cl-list").bounding_box()
        box = await left.bounding_box()
        assert box and below and box["y"] >= below["y"] + below["height"]
        await left.get_by_role("button", name="Delete the file for Notes").click()
        await expect(page.locator("#ask-title")).to_have_text("Delete this file?")
        await expect(page.locator("#ask-ok")).to_have_text("Delete")
        await page.click("#ask-ok")
        await expect(left).to_be_hidden()
        assert not (Path.cwd() / "classifiers" / "memory-relevance.md").exists()


async def test_a_removed_packages_file_a_watch_uses_is_not_left_over(
    tmp_path: Path, sock_path: Path, browser: Browser
) -> None:
    async with _classifiers(tmp_path, sock_path, browser, prepare=_remove_memory) as (
        app,
        page,
    ):
        await app.monitor_service.create(
            description="notes",
            watch_channel="imessage",
            wake_channel="web",
            wake_thread="main",
            predicate={
                "kind": "classifier",
                "classifier": "memory-relevance",
                "fire_label": "YES",
                "scope": {"sender": "friend"},
            },
        )
        await page.reload()
        await open_settings(page)
        await page.click("#st-tab-classifiers")
        await expect(page.locator("#cl-list > li")).to_have_count(len(SHIPPED) + 1)
        await expect(page.locator("#cl-left")).to_be_hidden()
        row = await _open(page, "Notes to recall")
        await expect(row).to_contain_text("Its package is no longer installed.")


async def test_editing_keeps_a_question_of_several_lines(
    tmp_path: Path, sock_path: Path, browser: Browser
) -> None:
    question = "Is this an escalation?\nA complaint counts."
    async with _classifiers(tmp_path, sock_path, browser) as (_, page):
        await _new(page, question)
        await expect(page.locator("#cl-ask")).to_have_value(question)
        await page.get_by_label("Answer 2", exact=True).fill("never")
        await page.get_by_label("Answer 2", exact=True).press("Tab")
        await page.click("#cl-save")
        await expect(page.locator("#cl-bar")).to_be_hidden()
        saved = (Path.cwd() / "classifiers/escalations.md").read_text()
        assert question in saved and "never" in saved
