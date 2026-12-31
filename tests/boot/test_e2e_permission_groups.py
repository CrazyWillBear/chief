"""The settings page's permission groups, in a real browser against a live daemon."""

import re
import sys
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import pytest
from playwright.async_api import Browser, Page, ViewportSize, expect

from chief.boot.app import App
from chief.config import load_raw
from chief.contacts import CONTACTS_NAME
from chief.permissions import Permissions
from chief.persistence.session_files import SessionFiles
from chief.persistence.squads import SquadStore
from tests.boot.browser import live_config, login, serving, wait_for
from tests.boot.test_e2e_squads import browser
from tests.boot.test_settings_panel import PHONE
from tests.fakes import FakeProvider, text_turn
from tests.peers.test_peers import owner

__all__ = ["browser"]  # fixture

pytestmark = [
    pytest.mark.browser,
    pytest.mark.timeout(120),
    pytest.mark.asyncio(loop_scope="module"),  # the loop its Chromium runs on
]

DESKTOP: ViewportSize = {"width": 1280, "height": 900}
SPILLING = """() => [...document.querySelectorAll('#settingspage *, dialog[open] *')]
  .filter((e) => e.getClientRects().length
    && e.getBoundingClientRect().right > innerWidth + 1)
  .map((e) => e.id || e.className || e.tagName)"""


@asynccontextmanager
async def _settings(
    tmp_path: Path,
    sock_path: Path,
    browser: Browser,
    size: ViewportSize = DESKTOP,
    provider: FakeProvider | None = None,
    **overrides: Any,
) -> AsyncIterator[tuple[App, Page]]:
    """A daemon with two chats, one of them a stranger's, and its settings page."""
    config = live_config(tmp_path, sock_path, **overrides)
    (config.db_path.parent / CONTACTS_NAME).write_text("+15550001111: Ana Silva\n")
    async with serving(config, provider or FakeProvider([])) as (app, base):
        await app.store.ensure_session("web:Research", "web")
        await app.store.ensure_session("+15550001111", "imessage")
        page = await browser.new_page(viewport=size)
        await login(page, base)
        await _open(page)
        yield app, page
        await page.close()


async def _open(page: Page) -> None:
    if await page.locator("#menu").is_visible():
        await page.click("#menu")
    await page.click("#settings-open")
    await page.click("#st-tab-groups")
    await expect(page.locator("#pg-list > li").first).to_be_visible()


async def _names(page: Page) -> list[str]:
    return await page.locator("#pg-list h3").all_text_contents()


def _row(page: Page, name: str) -> str:
    return f'#pg-list > li[data-name="{name}"]'


async def _make(page: Page, name: str, *titles: str) -> None:
    await page.click("#pg-new")
    await page.fill("#pg-name", name)
    for title in titles:
        await page.locator(".pg-tool", has_text=title).locator("input").check()
    await page.click("#pg-save")
    await expect(page.locator("#pg-dialog")).to_be_hidden()
    await expect(page.locator(_row(page, name))).to_be_visible()


async def test_the_page_opens_in_the_chats_place_and_a_chat_closes_it(
    tmp_path: Path, sock_path: Path, browser: Browser
) -> None:
    async with _settings(tmp_path, sock_path, browser) as (_, page):
        await expect(page.locator("#title")).to_have_text("Settings")
        await expect(page.locator("#input")).to_be_hidden()
        names = await _names(page)
        assert names[:3] == ["full", "developer", "file-ops"]
        assert names[-2:] == ["basic", "texting"]
        texting = page.locator(_row(page, "texting"))
        await expect(texting).to_contain_text("Used by Ana Silva")
        user = texting.get_by_text("Ana Silva", exact=True)
        await expect(user).to_have_attribute("title", "+15550001111")
        await expect(texting).not_to_contain_text("read all chats")
        full = page.locator(_row(page, "full"))
        await expect(full).to_contain_text(
            "Can use every tool. Can read all chats\u2019 messages."
        )

        await page.locator('#buflist li[data-thread="web:Research"] .open').click()
        await expect(page.locator("#settingspage")).to_be_hidden()
        await expect(page.locator("#title")).to_have_text("Research")
        await expect(page.locator("#input")).to_be_visible()


async def test_a_chat_renamed_meanwhile_shows_its_new_name(
    tmp_path: Path, sock_path: Path, browser: Browser
) -> None:
    async with _settings(tmp_path, sock_path, browser) as (_, page):
        chat = page.locator('#buflist li[data-thread="+15550001111"] .open')
        await chat.click()
        await expect(page.locator("#title")).to_have_attribute("title", "+15550001111")
        await _open(page)
        await expect(page.locator("#title")).to_have_attribute("title", "")

        (tmp_path / CONTACTS_NAME).write_text("+15550001111: Ana Costa\n")
        await page.evaluate("loadSessions()")

        texting = page.locator(_row(page, "texting"))
        await expect(texting).to_contain_text("Used by Ana Costa")


async def test_a_group_is_made_moved_by_keyboard_renamed_and_deleted(
    tmp_path: Path, sock_path: Path, browser: Browser
) -> None:
    async with _settings(tmp_path, sock_path, browser) as (app, page):
        await page.click("#pg-new")
        await page.fill("#pg-name", "notes")
        await page.locator(".pg-choices label", has_text="Teal").click()
        await page.fill("#pg-filter", "write_file")  # by its real name
        await expect(page.locator(".pg-tool")).to_have_count(1)
        await page.locator(".pg-tool input").check()
        await expect(page.locator("#pg-says")).to_have_text("Can write files.")
        place = page.locator("#pg-place")
        await expect(place).to_contain_text("Starts above")
        above = re.findall(r"above (\S+) in", await place.inner_text())[0]
        await page.click("#pg-save")
        await expect(page.locator(_row(page, "notes"))).to_contain_text("Not used")
        names = await _names(page)
        at = names.index("notes")
        assert names[at + 1] == above
        saved = load_raw(Path("config.yaml"))["tool_profiles"]["notes"]
        assert saved == {"allow": ["write_file"], "color": "teal"}

        await page.get_by_role("button", name="Move notes up").focus()
        await page.keyboard.press("Enter")
        await expect(page.locator("#pg-list h3").nth(at - 1)).to_have_text("notes")
        await expect(page.get_by_role("button", name="Move notes up")).to_be_focused()

        SessionFiles().set_tools_list("web:Research", ["notes"])
        await page.get_by_role("button", name="Change notes").click()
        await page.fill("#pg-name", "diary")
        await page.click("#pg-save")
        await expect(page.locator(_row(page, "diary"))).to_contain_text("Research")
        assert (await _names(page)).index("diary") == at - 1
        assert SessionFiles().naming("diary") == {"web:Research": ["diary"]}

        squads = SquadStore(app.store._factory)
        crew = await squads.insert("crew", "web:Research", made=False)
        await squads.set_permission_groups({crew.id: ["diary"]})
        await _open(page)
        users = page.locator(_row(page, "diary"))
        await expect(users).to_contain_text("new members of squad crew")

        await page.get_by_role("button", name="Delete diary").click()
        await expect(page.locator("#pg-delete-body")).to_contain_text("Research")
        await expect(page.locator("#pg-delete-body")).to_contain_text("squad crew")
        await page.select_option("#pg-instead", "basic")
        await page.click("#pg-delete-ok")
        await expect(page.locator(_row(page, "diary"))).to_have_count(0)
        assert SessionFiles().naming("basic") == {"web:Research": ["basic"]}
        [crew] = await squads.all()
        assert crew.permission_groups == ("basic",)


async def test_a_save_changes_what_a_running_chat_is_offered(
    tmp_path: Path, sock_path: Path, browser: Browser
) -> None:
    provider = FakeProvider([text_turn("one"), text_turn("two"), text_turn("three")])

    async def offered(app: App, turn: int) -> set[str]:
        await app.dispatcher.handle(owner("web", "web:Research", "go"))
        await wait_for(lambda: len(provider.tool_specs) == turn)
        return {spec.name for spec in provider.tool_specs[-1]}

    async with _settings(tmp_path, sock_path, browser, provider=provider) as (
        app,
        page,
    ):
        await _make(page, "mine", "Read files")
        SessionFiles().set_tools_list("web:Research", ["mine"])
        first = await offered(app, 1)
        assert "read_file" in first and "write_file" not in first

        for turn, (add, drop) in enumerate(
            (("write_file", "read_file"), ("read_file", "write_file")), start=2
        ):
            await page.get_by_role("button", name="Change mine").click()
            await page.locator(f'[data-key="tool {add}"]').check()
            await page.locator(f'[data-key="tool {drop}"]').uncheck()
            await page.click("#pg-save")
            await expect(page.locator("#pg-dialog")).to_be_hidden()
            now = await offered(app, turn)
            assert add in now and drop not in now


async def test_a_powerful_tool_for_other_people_asks_and_a_refusal_keeps_the_draft(
    tmp_path: Path, sock_path: Path, browser: Browser
) -> None:
    async with _settings(tmp_path, sock_path, browser) as (_, page):
        await page.get_by_role("button", name="Change texting").click()
        await expect(page.locator("#pg-name")).to_be_disabled()
        shell = page.locator('[data-key="tool shell"]')
        await shell.check()
        await page.click("#pg-save")
        body = page.locator("#ask-body")
        await expect(body).to_contain_text(
            "\n+15550001111 (Ana Silva): terminal commands"
        )
        await expect(body).to_contain_text("\nNew chats with other people: terminal")
        await page.locator("#ask").get_by_role("button", name="Cancel").click()
        await expect(page.locator("#pg-problem")).to_have_text("Nothing was changed.")
        await expect(shell).to_be_checked()
        assert not Path("config.yaml").exists() or "tool_profiles" not in load_raw(
            Path("config.yaml")
        )
        await page.click("#pg-save")
        await page.click("#ask-ok")
        row = page.locator(_row(page, "texting"))
        await expect(row).to_contain_text("run commands")

        await page.click("#pg-new")
        await page.fill("#pg-name", "Texting")
        await page.locator('[data-key="tool reply"]').check()
        await page.click("#pg-save")
        problem = page.locator("#pg-problem")
        await expect(problem).to_have_text("There is already a group named texting.")
        await expect(page.locator('[data-key="tool reply"]')).to_be_checked()


async def test_full_leaves_a_tool_out_and_goes_back_to_the_original(
    tmp_path: Path, sock_path: Path, browser: Browser
) -> None:
    async with _settings(tmp_path, sock_path, browser) as (_, page):
        row = page.locator(_row(page, "full"))
        back = page.get_by_role("button", name="Put full back to the original")
        await expect(back).to_have_count(0)
        await page.get_by_role("button", name="Change full").click()
        await expect(page.locator("#pg-hand")).to_have_count(0)  # no box for its "*"
        await page.locator('[data-key="tool shell"]').uncheck()
        await page.click("#pg-save")
        await expect(row).to_contain_text(
            "Can use every tool, but not run commands. Can read all"
        )
        assert load_raw(Path("config.yaml"))["tool_profiles"]["full"] == {
            "allow": ["*"],
            "deny": ["shell"],
            "permissions": {"chats": "all"},
        }
        await back.click()
        await expect(page.locator("#pg-delete-body")).to_contain_text("Your changes")
        await page.get_by_role("button", name="Put it back").click()
        await expect(row).to_contain_text("Can use every tool. Can read")
        await expect(back).to_have_count(0)
        assert "tool_profiles" not in load_raw(Path("config.yaml"))


async def test_a_groups_switches_give_its_chats_permissions_at_once(
    tmp_path: Path, sock_path: Path, browser: Browser
) -> None:
    async with _settings(tmp_path, sock_path, browser) as (app, page):

        def held() -> Permissions:
            sets = app.dispatcher._manager.tool_sets
            return sets.permissions("+15550001111", other_people=True)

        await page.click("#pg-new")
        await page.fill("#pg-name", "reach")
        await page.get_by_role("checkbox", name="Reach any file").check()
        says = page.locator("#pg-says")
        await expect(says).to_have_text(
            "Gives permissions and no tools. Can reach any file."
        )
        await page.click("#pg-save")  # nobody has it yet, so nothing is asked
        await expect(page.locator(_row(page, "reach"))).to_contain_text("any file")
        SessionFiles().set_tools_list("+15550001111", ["texting", "reach"])
        assert (held().files, held().internet) == ("any", "ask")

        await page.get_by_role("button", name="Change reach").click()
        net = page.get_by_role("checkbox", name="Use the internet from the terminal")
        await net.focus()
        await page.keyboard.press("Space")
        await expect(net).to_be_focused()
        await expect(net).to_have_accessible_description(
            re.compile("other programs on this computer and your home network")
        )
        await page.click("#pg-save")
        body = page.locator("#ask-body")
        await expect(body).to_contain_text("Every chat with this group could use")
        await expect(body).to_contain_text("+15550001111 (Ana Silva): using the")
        await page.click("#ask-ok")
        await expect(page.locator("#pg-dialog")).to_be_hidden()
        assert held().internet == "yes"

        await page.get_by_role("button", name="Change reach").click()
        await net.uncheck()
        await page.click("#pg-save")
        await expect(page.locator("#pg-dialog")).to_be_hidden()
        assert (held().files, held().internet) == ("any", "ask")


async def test_a_chat_left_without_a_group_is_named_with_its_key(
    tmp_path: Path, sock_path: Path, browser: Browser
) -> None:
    async with _settings(tmp_path, sock_path, browser) as (_, page):
        await _make(page, "mine", "Reply")
        delete = page.get_by_role("button", name="Delete mine")
        await delete.click()
        SessionFiles().set_tools_list("+15550001111", ["mine"])  # since the page loaded
        await page.click("#pg-delete-ok")
        problem = page.locator("#pg-delete-problem")
        await expect(problem).to_contain_text("+15550001111 (Ana Silva)")

        await page.click("#pg-delete-cancel")
        await _open(page)
        await expect(page.locator(_row(page, "mine"))).to_contain_text("Ana Silva")
        await delete.click()
        body = page.locator("#pg-delete-body")
        await expect(body).to_contain_text("+15550001111 (Ana Silva)")


async def test_a_broken_entry_shows_and_a_pattern_survives_a_save(
    tmp_path: Path, sock_path: Path, browser: Browser
) -> None:
    async with _settings(tmp_path, sock_path, browser) as (_, page):
        Path("config.yaml").write_text(
            "tool_profiles: {odd: {allow: 3}, mine: {allow: ['read_*'], "
            "permissions: {chats: all}}}\n"
        )
        await _open(page)
        await expect(page.locator(_row(page, "odd"))).to_contain_text("must be a list")
        await page.get_by_role("button", name="Delete odd").click()
        await page.click("#pg-delete-ok")
        await expect(page.locator(_row(page, "odd"))).to_have_count(0)
        assert "odd" not in load_raw(Path("config.yaml"))["tool_profiles"]

        await page.get_by_role("button", name="Change mine").click()
        await expect(page.locator("#pg-hand")).to_have_text("Lets in read_*")
        await page.locator('[data-key="tool read_file"]').uncheck()
        await page.locator('[data-key="tool reply"]').check()
        says = page.locator("#pg-says")
        await expect(says).to_contain_text("Can read all chats\u2019 messages.")
        await page.click("#pg-save")
        await expect(page.locator("#pg-dialog")).to_be_hidden()
        saved = load_raw(Path("config.yaml"))["tool_profiles"]["mine"]
        assert saved == {
            "allow": ["read_*", "reply"],
            "deny": ["read_file"],
            "permissions": {"chats": "all"},
        }


async def test_on_a_phone_nothing_spills_and_save_stays_in_reach(
    tmp_path: Path, sock_path: Path, browser: Browser
) -> None:
    async with _settings(tmp_path, sock_path, browser, PHONE) as (_, page):
        await _make(page, "a-group-with-a-name-as-long-as-can-be-40", "Reply")
        assert await page.evaluate(SPILLING) == []
        await page.get_by_role("button", name="Change a-group").click()
        await page.evaluate("document.getElementById('pg-body').scrollTop = 1e6")
        await expect(page.locator("#pg-save")).to_be_in_viewport()
        await expect(page.locator(".pg-tool").last).to_be_in_viewport()
        assert await page.evaluate(SPILLING) == []


async def test_a_default_that_gives_the_internet_is_saved_once_the_owner_agrees(
    tmp_path: Path, sock_path: Path, browser: Browser
) -> None:
    async with _settings(tmp_path, sock_path, browser) as (_, page):
        await page.click("#pg-new")
        await page.fill("#pg-name", "net")
        net = page.get_by_role("checkbox", name="Use the internet from the terminal")
        await net.check()
        await page.click("#pg-save")
        await page.click("#ask-ok")
        await expect(page.locator("#pg-dialog")).to_be_hidden()

        form = page.locator("#pg-default-form")
        await form.get_by_role("checkbox", name="net", exact=True).check()
        save = form.get_by_role("button", name="Save default")
        await save.click()
        body = page.locator("#ask-body")
        await expect(body).to_contain_text("New squad members, by default")
        await page.locator("#ask").get_by_role("button", name="Cancel").click()
        await expect(page.locator("#toast")).to_contain_text("Nothing was changed")
        assert "new_member_groups" not in load_raw(Path("config.yaml"))

        await save.click()
        await page.click("#ask-ok")
        await expect(page.locator("#toast")).to_contain_text("Saved the default")
        assert "net" in load_raw(Path("config.yaml"))["new_member_groups"]


async def test_the_default_for_new_squad_members_is_ticked_saved_and_refused_empty(
    tmp_path: Path, sock_path: Path, browser: Browser
) -> None:
    async with _settings(tmp_path, sock_path, browser) as (_, page):
        form = page.locator("#pg-default-form")
        developer = form.get_by_role("checkbox", name="developer", exact=True)
        basic = form.get_by_role("checkbox", name="basic", exact=True)
        await expect(developer).to_be_checked()
        await expect(basic).not_to_be_checked()
        await expect(form).to_contain_text("Only for members made after you save")
        by_default = "new squad members, by default"
        await expect(page.locator(_row(page, "developer"))).to_contain_text(by_default)

        # Moving a group reads the page again, which keeps ticks not saved yet.
        await basic.check()
        await developer.uncheck()
        await page.get_by_role("button", name="Move basic up").click()
        await expect(page.get_by_role("button", name="Move basic up")).to_be_focused()
        await expect(basic).to_be_checked()
        await form.get_by_role("button", name="Save default").click()
        await expect(page.locator("#toast")).to_contain_text("Saved the default")
        await expect(page.locator(_row(page, "basic"))).to_contain_text(by_default)
        assert load_raw(Path("config.yaml"))["new_member_groups"] == ["basic"]

        await basic.uncheck()
        await form.get_by_role("button", name="Save default").click()
        await expect(page.locator("#toast")).to_have_class("bad")
        assert load_raw(Path("config.yaml"))["new_member_groups"] == ["basic"]

        # Ticks never saved are gone once the page is opened again.
        await page.locator('#buflist li[data-thread="web:Research"] .open').click()
        await _open(page)
        await expect(basic).to_be_checked()


# Tools enough that what is listed after them starts below the dialog's end.
MANY_TOOLS = """
from mcp.server.fastmcp import FastMCP

mcp = FastMCP("many")
for n in range(30):
    mcp.add_tool(lambda: "", name=f"tool_{n}")
mcp.run()
"""


@pytest.mark.parametrize("by", ["mouse", "keyboard"])
async def test_a_choice_far_down_leaves_the_dialog_where_it_is(
    tmp_path: Path, sock_path: Path, browser: Browser, by: str
) -> None:
    (tmp_path / "server.py").write_text(MANY_TOOLS)
    server = {"command": [sys.executable, str(tmp_path / "server.py")]}
    servers = {"archive": server, "broker": {**server, "opt_in": True}}
    async with _settings(tmp_path, sock_path, browser, mcp_servers=servers) as (
        _,
        page,
    ):
        await page.get_by_role("button", name="Change full").click()
        some = page.locator('[data-key="pg-service broker some"]')
        picked = page.locator("label.set-state", has=some)
        if by == "mouse":
            await picked.click()
        else:
            await page.locator('[data-key="pg-service broker none"]').focus()
            await page.keyboard.press("ArrowRight")

        await expect(some).to_be_checked()
        await expect(some).to_be_focused()
        assert await page.locator("#pg-dialog").evaluate("d => d.scrollTop") == 0
        for shown in (page.locator("#pg-title"), picked, page.locator("#pg-save")):
            await expect(shown).to_be_in_viewport()
