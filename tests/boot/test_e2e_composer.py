"""The message box's model, effort and room, and the line of subagents above it, in a
real browser against a live daemon. Only the LLM is stubbed. States a test can't reach
in good time (eight runs, a timeout) are sent to the page as the server's own frames.
Opt-in: marked ``browser`` like the other e2e tests."""

import asyncio
import re
import time
from collections.abc import AsyncIterator, Callable
from contextlib import AbstractAsyncContextManager, asynccontextmanager
from pathlib import Path
from typing import Any

import pytest
from playwright.async_api import (
    Browser,
    FloatRect,
    Locator,
    Page,
    Route,
    ViewportSize,
    expect,
)

from chief.adapters.base import Message
from chief.approvals import Answer, Approval, Card
from chief.boot.app import App
from chief.config import AliasSpec
from tests.boot.browser import PASSWORD, free_port, login, wait_for, wait_served
from tests.boot.test_e2e_squads import _squads, browser
from tests.fakes import FakeProvider, text_turn, tool_turn, write_settings
from tests.subagents.test_subagents_async import (
    SPAWN_PASSES,
    SUB_PROMPT,
    daemon,
    spawn,
)

__all__ = ["browser"]  # fixture

pytestmark = [
    pytest.mark.browser,
    pytest.mark.timeout(120),
    pytest.mark.asyncio(loop_scope="module"),  # the loop its Chromium runs on
]

DESKTOP: ViewportSize = {"width": 1280, "height": 800}
PHONE: ViewportSize = {"width": 390, "height": 844}
CHAT = "web:main"
TASK = "dig into it"
PART_KEYS = "prompt files notes tools people replies results summary".split()
HOSTILE = '<img src=x onerror="window.broke = 1">'
# What a press must have room for on a phone.
TOO_SMALL = """(selector) => [...document.querySelectorAll(selector)]
  .filter((e) => e.getClientRects().length && e.getBoundingClientRect().height < 44)
  .map((e) => e.id || e.className || e.textContent)"""
Open = Callable[..., AbstractAsyncContextManager[tuple[App, Page]]]


def _tokens(size: str) -> float:
    """The number in "about 1.2k tokens"."""
    number = size.split()[1]
    return float(number.rstrip("k")) * (1000 if number.endswith("k") else 1)


@pytest.fixture
def cockpit(tmp_path: Path, sock_path: Path, browser: Browser) -> Open:
    """Opens a daemon with Main and Trip, showing Main."""

    @asynccontextmanager
    async def opened(
        provider: FakeProvider | None = None, size: ViewportSize = DESKTOP
    ) -> AsyncIterator[tuple[App, Page]]:
        port = free_port()
        settings: dict[str, Any] = {
            **SPAWN_PASSES,
            "web_password": PASSWORD,
            "web_port": port,
            "provider_aliases": {"fast": AliasSpec("default", "vendor/fast")},
        }
        script = provider or FakeProvider([])
        async with daemon(tmp_path, sock_path, script, **settings) as (app, _, _t):
            base = f"http://127.0.0.1:{port}"
            await wait_served(base)
            await app.store.ensure_session("web:Trip", "web")
            page = await browser.new_page(viewport=size)
            await login(page, base)
            await _go(page, CHAT)
            await wait_for(lambda: app.hub.is_watched(CHAT))
            yield app, page
            await page.close()

    return opened


async def _go(page: Page, thread: str) -> None:
    """Choose a chat in the list, through its drawer where that is folded away."""
    if await page.locator("#menu").is_visible():
        await page.click("#menu")
    await page.locator(f'#buflist li[data-thread="{thread}"] .open').click()
    await expect(page.locator("#mbtn")).to_be_visible()


async def _say(page: Page, text: str) -> None:
    await page.fill("#input", text)
    await page.locator("#sendbtn").click()


def _run(number: int, status: str, **fields: Any) -> dict[str, Any]:
    ended = fields.get("outcome")
    return {
        "id": f"sub:{CHAT}:{number:06}",
        "name": "researcher",
        "task": f"task {number}",
        "status": status,
        "outcome": None,
        "started": time.time() - 250,
        "ended": time.time() if ended else None,
        "model": "test-model",
        "effort": "medium",
        "groups": ["full"],
        "same_as_chat": False,
        "last_message": f"note {number}",
        "tokens": 48_200,
        "cost": 0.14,
        **fields,
    }


def _runs(app: App, *runs: dict[str, Any], thread: str = CHAT) -> None:
    frame = {"type": "subagents", "thread": thread, "subagents": list(runs)}
    app.hub.to_watchers(thread, frame)


def _composer(app: App, thread: str = CHAT, **fields: Any) -> None:
    frame = {
        "type": "composer",
        "thread": thread,
        "model": None,
        "default_model": "test-model",
        "profile": None,
        "profiles": ["Everyday"],
        "default_profile": "Everyday",
        "running": "test-model",
        "spent": False,
        "effort": None,
        "effort_now": "medium",
        "effort_source": "built-in",
        "effort_sent": True,
        "models": [{"name": "test-model", "effort": True, "fits": True}],
        "room": {"used": 280_000, "limit": 400_000},
        "finished": False,
        **fields,
    }
    app.hub.to_watchers(thread, frame)


def _row(page: Page, task: str) -> Locator:
    return page.locator("#sheet .hp-row", has_text=task)


async def _effort(menu: Locator, level: str) -> None:
    """Press an effort's pill, as the owner does: the radio itself is unseen."""
    await menu.locator(".set-state").get_by_text(level, exact=True).click()


async def _box(page: Page, selector: str) -> FloatRect:
    found = await page.locator(selector).bounding_box()
    assert found
    return found


async def test_model_and_effort_change_at_the_box_and_in_the_panel_alike(
    cockpit: Open,
) -> None:
    async with cockpit() as (_, page):
        button = page.locator("#mbtn")
        await expect(button).to_contain_text("test-model")
        await expect(button).to_contain_text("Default (Everyday), medium effort")
        await expect(page.locator("#model")).to_have_text("")

        await button.click()
        menu = page.get_by_role("dialog", name="Model and effort")
        await expect(menu.get_by_role("combobox", name="Profile")).to_be_focused()
        await expect(menu).to_contain_text("Default (test-model)")
        await _effort(menu, "High")
        await expect(button).to_contain_text(
            "Default (Everyday), changed here, high effort"
        )
        # Drawn again with the change: still open, the choice still under the hand.
        await expect(menu.get_by_role("radio", name="High", exact=True)).to_be_focused()
        await page.keyboard.press("Escape")
        await expect(menu).to_be_hidden()
        await expect(button).to_be_focused()

        await page.click("#policy-btn")
        await expect(page.locator("#cp-effort")).to_have_value("high")
        await expect(page.locator("#pol-runs")).to_contain_text("Effort: high")
        await page.locator("#cp-model").select_option("fast")
        await expect(button).to_contain_text("fast")
        await expect(page.locator("#pol-runs")).to_contain_text("Model: fast")
        await button.click()
        await expect(menu.get_by_role("radio", name="fast", exact=True)).to_be_checked()
        await menu.get_by_role("radio", name=re.compile("^Default \\(")).check()
        await expect(page.locator("#cp-model")).to_have_value("")


async def test_a_new_chat_has_no_room_yet_and_a_reply_brings_it(cockpit: Open) -> None:
    async with cockpit(FakeProvider([text_turn("hello")])) as (_, page):
        room = page.locator("#rbtn")
        await expect(room).to_contain_text("Room not known yet")
        await page.click("#newbuf")
        await expect(room).to_contain_text("Room not known yet")
        await expect(page.locator("#mbtn")).to_contain_text("test-model")
        await page.click("#mbtn")
        menu = page.get_by_role("dialog", name="Model and effort")
        await expect(menu).to_contain_text("after its first message")
        await page.keyboard.press("Escape")

        await _say(page, "plan a trip")
        await expect(room).to_contain_text("% room left")
        await room.click()
        details = page.get_by_role("dialog", name=re.compile("% room left"))
        await expect(details).to_contain_text(re.compile("About .+ now. Shortens at "))

        # Asked once, with keeping everything the answer in hand.
        await details.get_by_role("button", name="Shorten now").click()
        ask = page.locator("#ask")
        await expect(ask.get_by_role("button", name="Keep everything")).to_be_focused()
        await ask.get_by_role("button", name="Shorten now").click()
        await expect(page.locator("#toast")).to_contain_text("nothing to compact")


async def test_the_room_details_show_what_fills_the_chat(
    cockpit: Open,
) -> None:
    read = tool_turn("read_file", {"path": "data/memory/Soul.md"})
    async with cockpit(FakeProvider([read, text_turn("hello there")])) as (app, page):
        # In the daemon's own folder, which the turn reads it from.
        Path("data/memory").mkdir(parents=True, exist_ok=True)
        Path("data/memory/Soul.md").write_text("Be kind and brief. " * 200)
        await _say(page, "read my soul " * 50)
        await expect(page.locator("#rbtn")).to_contain_text("% room left")
        await expect(page.locator("#working")).to_be_hidden()
        await page.click("#rbtn")
        details = page.locator("#rm")
        bar = details.get_by_role("group", name="What fills this chat")
        lines = details.get_by_role("listitem")
        names = [
            "Chief\u2019s own prompt",
            "Soul and Instructions",
            "Tool descriptions",
            "Messages from people",
            "Chief\u2019s messages",
            "Tool results",
        ]
        for name in names:
            await expect(lines.filter(has_text=name)).to_contain_text(
                re.compile(r"about [\d.]+k? tokens")
            )
            await expect(bar.get_by_role("img", name=re.compile(name))).to_be_visible()
        # Biggest first in the list; the bar keeps the parts' own order.
        sizes = await lines.locator(".size").all_inner_texts()
        tokens = [_tokens(size) for size in sizes]
        assert tokens == sorted(tokens, reverse=True)
        order = await bar.locator(".part").evaluate_all(
            "parts => parts.map((p) => p.dataset.part)"
        )
        assert order == [k for k in PART_KEYS if k in order]
        widths = await bar.locator(".part").evaluate_all(
            "parts => parts.map((p) => p.getBoundingClientRect().width)"
        )
        assert (
            min(widths) >= 6
            and sum(widths) < (await _box(page, "#rm .parts-bar"))["width"]
        )

        soul = lines.filter(has_text="Soul and Instructions")
        label = details.locator(".part-tip")
        await expect(label).to_be_hidden()
        await soul.hover()
        await expect(label).to_contain_text("Soul and Instructions: about ")
        await expect(soul).to_have_class("on")
        shown = await _box(page, "#rm .part-tip")
        listed = await _box(page, "#rm .parts-list")
        explained = await page.get_by_text("When the room runs out").bounding_box()
        assert explained
        assert shown["y"] >= listed["y"] + listed["height"]
        assert shown["y"] + shown["height"] <= explained["y"]
        await bar.get_by_role("img", name=re.compile("^Tool results")).focus()
        await page.mouse.move(0, 0)
        await expect(label).to_contain_text("Tool results: about ")
        await expect(lines.filter(has_text="Tool results")).to_have_class("on")

        # The small bar fills as the chat is used, by what the words leave out.
        left = await page.locator("#rbtn .l1").inner_text()
        meter = page.locator("#rbtn .meter i")
        used = 100 - int(left.split("%")[0])
        assert await meter.evaluate("e => e.style.width") == f"{used}%"

        # Nearly out of room: the title and the outline warn, the parts keep colours.
        _composer(app, room={"used": 399_000, "limit": 400_000})
        await expect(details.get_by_role("heading")).to_have_class("low")
        await expect(bar).to_have_class("parts-bar low")
        await expect(soul).to_be_visible()

        await page.set_viewport_size(PHONE)
        await expect(details).to_be_visible()
        assert await details.evaluate("e => e.scrollWidth <= e.clientWidth")


async def _asked(urls: list[str], times: int) -> None:
    await wait_for(lambda: len(urls) >= times)


async def test_a_split_the_total_has_outgrown_is_read_again(cockpit: Open) -> None:
    async with cockpit() as (app, page):
        asked: list[str] = []
        held = asyncio.Event()

        async def answer(route: Route) -> None:
            asked.append(route.request.url)
            if len(asked) > 1:
                await held.wait()
            part = "results" if len(asked) == 1 else "summary"
            await route.fulfill(json={"parts": {part: 1}})

        await page.route("**/context?*", answer)
        _composer(app)
        await expect(page.locator("#rbtn")).to_contain_text("30% room left")
        await page.click("#rbtn")
        lines = page.locator("#rm").get_by_role("listitem")
        await expect(lines).to_contain_text(["Tool results"])

        # A larger total keeps the split, scaled to it.
        _composer(app, room={"used": 300_000, "limit": 400_000})
        await expect(lines).to_contain_text(["about 300k"])
        assert len(asked) == 1

        # A smaller one, or another limit, drops it until the new one is here.
        for asks, limit in enumerate((400_000, 2), start=2):
            _composer(app, room={"used": 100_000, "limit": limit})
            await expect(page.locator("#rm .meter")).to_be_visible()
            await expect(lines).to_have_count(0)
            await _asked(asked, asks)
            # The shorter popup is still at its button, not where the taller one was.
            popup, button = await _box(page, "#rm"), await _box(page, "#rbtn")
            assert popup["y"] + popup["height"] == pytest.approx(button["y"] - 6, abs=2)
        held.set()
        await expect(lines).to_contain_text(["Earlier summary"])
        assert len(asked) == 3


async def test_a_part_of_the_bar_keeps_the_focus_through_a_new_split(
    cockpit: Open,
) -> None:
    async with cockpit() as (app, page):
        asked: list[str] = []
        held = asyncio.Event()

        async def answer(route: Route) -> None:
            asked.append(route.request.url)
            if len(asked) > 1:
                await held.wait()
            await route.fulfill(json={"parts": {"people": 1, "results": 1}})

        await page.route("**/context?*", answer)
        _composer(app)
        await expect(page.locator("#rbtn")).to_contain_text("30% room left")
        await page.click("#rbtn")
        part = page.locator('#rm .part[data-part="results"]')
        await part.focus()

        _composer(app, room={"used": 200_000, "limit": 400_000})
        await expect(part).to_have_count(0)
        await expect(page.locator("#rm")).to_be_focused()
        # Drawn again while the parts are still gone.
        _composer(app, room={"used": 240_000, "limit": 400_000})
        await expect(page.locator("#rm h2")).to_have_text("40% room left")
        held.set()
        await expect(part).to_be_focused()


async def test_the_way_to_change_the_point_leads_to_the_panels_field(
    cockpit: Open,
) -> None:
    async with cockpit(FakeProvider([text_turn("hello")])) as (_, page):
        await _say(page, "hi")
        await expect(page.locator("#rbtn")).to_contain_text("% room left")
        await page.click("#rbtn")
        await page.get_by_role("button", name="Change when it shortens").click()
        field = page.locator("#cp-limit")
        await expect(field).to_be_focused()
        await expect(page.locator("#rm")).to_be_hidden()
        await field.fill("20k")
        await field.press("Enter")
        await expect(page.locator("#cp-room")).to_contain_text("Shortens at 20k")
        await page.click("#rbtn")
        await expect(page.locator("#rm")).to_contain_text("Shortens at 20k")


async def test_a_change_during_a_reply_counts_from_the_next_one(
    cockpit: Open,
) -> None:
    hold = asyncio.Event()
    provider = FakeProvider([])
    provider.route("SLOW", [text_turn("done")], hold=hold)
    async with cockpit(provider) as (_, page):
        await _say(page, "SLOW one")
        await expect(page.locator("#working")).to_be_visible()
        button = page.locator("#mbtn")
        await button.click()
        menu = page.get_by_role("dialog", name="Model and effort")
        await expect(menu).to_contain_text("keeps what it started with")
        await _effort(menu, "Low")
        await expect(button).to_contain_text("From the next reply")
        await page.keyboard.press("Escape")
        await page.fill("#input", "half a thought")
        hold.set()
        await expect(button).to_contain_text(
            "Default (Everyday), changed here, low effort"
        )
        await expect(page.locator("#input")).to_have_value("half a thought")


async def test_a_subagent_is_listed_opened_and_cancelled(cockpit: Open) -> None:
    provider = FakeProvider([])
    provider.route(SUB_PROMPT, [text_turn("found 42")], hold=asyncio.Event())
    provider.route("NEXT", [text_turn("ok")])
    provider.route("from subagent", [text_turn("it was cancelled")])
    provider.route("SPAWN-IT", [spawn(), text_turn("spawned it")])
    async with cockpit(provider) as (_, page):
        await expect(page.locator("#bar")).to_be_hidden()
        before = await _box(page, "#input")
        await _say(page, "SPAWN-IT")
        bar = page.get_by_role("button", name="1 subagent working")
        await expect(bar).to_be_visible()
        # Nothing jumps (the emptied text box may settle by a fraction of a pixel).
        assert (await _box(page, "#input"))["y"] == pytest.approx(before["y"], abs=1)
        await expect(bar).to_have_attribute("aria-expanded", "false")

        await bar.click()
        row = _row(page, TASK)
        await expect(row).to_contain_text("Working")
        await expect(row.locator(".icon")).to_have_attribute("data-status", "working")
        await row.locator(".hp-sum").click()
        await expect(row).to_contain_text("test-model")
        await expect(row).to_contain_text("medium")

        cancel = row.get_by_role("button", name="Cancel subagent")
        await cancel.click()
        ask = page.locator("#ask")
        await expect(ask.get_by_role("button", name="Keep it")).to_be_focused()
        await page.keyboard.press("Enter")
        await expect(ask).to_be_hidden()
        await expect(row).to_contain_text("Working")

        await cancel.click()
        await ask.get_by_role("button", name="Cancel subagent").click()
        await expect(row.locator(".hp-state")).to_contain_text("Cancelled")
        await expect(cancel).to_be_hidden()
        await expect(row.locator(".icon")).to_have_attribute("data-status", "stopped")

        await _say(page, "NEXT")
        await expect(page.locator("#bar")).to_be_hidden()
        await expect(page.locator("#sheet")).to_be_hidden()


async def test_rows_keep_their_order_focus_and_open_state_through_updates(
    cockpit: Open,
) -> None:
    async with cockpit() as (app, page):
        first, second = _run(1, "working"), _run(2, "queued", tokens=0)
        _runs(app, first, second)
        await page.fill("#input", "half a thought")
        await page.get_by_role("button", name="2 subagents working").click()
        row = _row(page, "task 1")
        await row.locator(".hp-sum").click()
        await expect(row.locator(".hp-sum")).to_have_attribute("aria-expanded", "true")
        await expect(row).to_contain_text("about $0.14")
        await expect(_row(page, "task 2")).to_contain_text("Not started")
        cancel = row.get_by_role("button", name="Cancel subagent")
        await cancel.focus()

        moved = {**first, "last_message": "a newer note", "tokens": 61_000}
        _runs(app, moved, {**second, "status": "working"}, _run(3, "asked"))
        await expect(row).to_contain_text("a newer note")
        await expect(row).to_contain_text("61k")
        await expect(cancel).to_be_focused()
        await expect(page.locator("#input")).to_have_value("half a thought")
        await expect(page.locator("#sheet .hp-task")).to_have_text(
            ["task 1", "task 2", "task 3"]
        )

        # Escape steps back one thing: the row, then the list.
        await page.keyboard.press("Escape")
        await expect(row.locator(".hp-more")).to_be_hidden()
        await expect(row.locator(".hp-sum")).to_be_focused()
        await page.keyboard.press("Escape")
        await expect(page.locator("#sheet")).to_be_hidden()
        await expect(page.locator("#bar")).to_be_focused()

        # Escape while typing closes the list and leaves the writing where it was.
        await page.click("#bar")
        await page.locator("#input").focus()
        await page.keyboard.press("Escape")
        await expect(page.locator("#sheet")).to_be_hidden()
        await expect(page.locator("#input")).to_be_focused()


async def test_every_status_has_its_words_and_an_ended_one_no_cancel(
    cockpit: Open,
) -> None:
    said = {
        "working": ("Working", None),
        "queued": ("Waiting its turn", None),
        "asked": ("Asked chief", None),
        "needs_ok": ("Needs your OK", "finished"),
        "finished": ("Finished", "finished"),
        "failed": ("Failed", "failed"),
        "timed_out": ("Ran out of time", "timed_out"),
        "cancelled": ("Cancelled", "cancelled"),
        "budget": ("Stopped by the budget", "budget"),
        "squad": ("Stopped by the squad", "squad"),
    }
    async with cockpit() as (app, page):
        runs = [
            _run(n, status, outcome=outcome)
            for n, (status, (_, outcome)) in enumerate(said.items())
        ]
        _runs(app, *runs)
        await page.click("#bar")
        await expect(page.locator("#sheet .hp-word")).to_have_text(
            [words for words, _ in said.values()]
        )
        # A card can outlive its run: it still needs an OK, but nothing to cancel.
        late = _row(page, "task 3")
        await late.locator(".hp-sum").click()
        await expect(late.get_by_role("button", name="Cancel subagent")).to_be_hidden()
        await expect(late).to_contain_text("It asked for your OK")


async def test_a_row_marks_its_permission_groups_as_the_header_does(
    cockpit: Open,
) -> None:
    async with cockpit() as (app, page):
        await expect(page.locator("#rank")).to_be_visible()
        # More groups than there is room for, without having to make them.
        await page.evaluate(
            "window.rankMarks = () =>"
            " ({top: {name: 'full', color: 'blue'}, dots: [], more: 2})"
        )
        _runs(app, _run(1, "working"))
        await page.click("#bar")
        row = _row(page, "task 1")
        await expect(row.locator(".hp-lists")).to_have_text("full+2")
        await row.locator(".hp-sum").click()
        await expect(row.locator("dt", has_text="Permission groups")).to_be_visible()
        await expect(row).to_contain_text("permission groups: full")
        await expect(row).not_to_contain_text("tool list")


async def test_a_row_with_its_chats_permissions_says_so(cockpit: Open) -> None:
    async with cockpit() as (app, page):
        same = _run(1, "working", groups=[], same_as_chat=True)
        _runs(app, same, _run(2, "working", groups=[]))
        await page.click("#bar")
        for task, words in (("task 1", "Same as the chat"), ("task 2", "None named")):
            row = _row(page, task)
            await row.locator(".hp-sum").click()
            await expect(row).to_contain_text(words)


async def test_shortening_a_chat_left_meanwhile_says_which_one(cockpit: Open) -> None:
    async with cockpit() as (app, page):
        held: asyncio.Queue[Route] = asyncio.Queue()
        await page.route("**/settings/compact", held.put)
        answers = [
            (200, "nothing to compact", "Main: nothing to compact"),
            (409, "a reply is running", "Main: Not shortened: a reply is running"),
        ]
        for status, body, told in answers:
            await _go(page, CHAT)
            await wait_for(lambda: app.hub.is_watched(CHAT))
            _composer(app)
            await expect(page.locator("#rbtn")).to_contain_text("30% room left")
            await page.click("#rbtn")
            await page.locator("#rm").get_by_role("button", name="Shorten now").click()
            await page.locator("#ask").get_by_role("button", name="Shorten now").click()
            request = await held.get()
            await _go(page, "web:Trip")
            await request.fulfill(status=status, body=body)
            await expect(page.locator("#toast")).to_have_text(told)


async def test_a_reply_starting_keeps_the_focus_in_the_room_details(
    cockpit: Open,
) -> None:
    hold = asyncio.Event()
    provider = FakeProvider([])
    provider.route("SLOW", [text_turn("done")], hold=hold)
    provider.route("FIRST", [text_turn("hello")])
    async with cockpit(provider) as (app, page):
        await _say(page, "FIRST")
        await expect(page.locator("#rbtn")).to_contain_text("% room left")
        await expect(page.locator("#working")).to_be_hidden()
        await page.click("#rbtn")
        details = page.locator("#rm")
        shorten = details.get_by_role("button", name="Shorten now")
        await expect(shorten).to_be_focused()
        slow = Message(channel="web", sender="owner", thread_key=CHAT, text="SLOW")
        turn = asyncio.create_task(app.dispatcher.handle(slow))
        await expect(shorten).to_be_disabled()
        assert await details.evaluate("e => e.contains(document.activeElement)")
        hold.set()
        await turn


async def test_a_subagents_own_words_are_only_ever_text(cockpit: Open) -> None:
    async with cockpit() as (app, page):
        long = HOSTILE + " and more" * 40
        _runs(
            app,
            _run(1, "working", name=HOSTILE, task=long, last_message=HOSTILE),
        )
        await page.click("#bar")
        row = _row(page, "and more")
        await row.locator(".hp-sum").click()
        await row.get_by_role("button", name="Show the whole task").click()
        await expect(row.locator(".hp-full")).to_have_text(long)
        await expect(row.locator("img")).to_have_count(0)
        assert await page.evaluate("window.broke") is None


async def test_a_card_names_the_subagent_that_asked(cockpit: Open) -> None:
    async with cockpit() as (app, page):
        app.hub.to_watchers(
            CHAT,
            {
                "type": "approval",
                "thread": CHAT,
                "id": 7,
                "question": "send it?",
                "subagent": {"id": f"sub:{CHAT}:000001", "name": "planner"},
            },
        )
        card = page.locator("#log .approval")
        await expect(card.locator(".ref")).to_contain_text(
            "Asked by the planner subagent"
        )
        _runs(app, _run(1, "needs_ok", name="planner"))
        await page.click("#bar")
        row = _row(page, "task 1")
        await row.locator(".hp-sum").click()
        await row.get_by_role("button", name="Show the question in the chat").click()
        await expect(page.locator("#sheet")).to_be_hidden()
        await expect(card).to_be_focused()


async def test_approvals_in_main_answers_another_chats_card(cockpit: Open) -> None:
    async with cockpit() as (app, page):
        broker = app.dispatcher._approvals
        assert broker is not None

        async def send(card: Card) -> None:
            return None

        card = await broker.park("web:Trip", lambda n: "Book it?", send)
        await _say(page, "/approvals")
        shown = page.locator("#log .approval")
        await expect(shown).to_contain_text("From Trip.")
        await expect(shown).to_contain_text("Book it?")
        await expect(shown.get_by_role("button", name="Always in Trip")).to_be_visible()
        # Under the command and its count, where the eye is.
        await expect(page.locator("#log > :last-child")).to_have_class("approval")

        await page.reload()
        await _go(page, CHAT)
        await expect(page.locator("#conn-label")).to_have_text("Connected")
        await expect(shown).to_have_count(0)
        await _say(page, "/approvals")
        await shown.get_by_role("button", name="Allow", exact=True).click()
        assert await card.future == Answer(Approval.ONCE)
        app.hub.to_watchers(CHAT, {"type": "delta", "thread": CHAT, "text": "So"})
        app.cards.closed(card, "once")  # what the gate does once a card is answered
        await expect(shown).to_have_count(0)
        # Main's own turn never waited on Trip's card.
        await expect(page.locator("#working-label")).to_have_text("Writing")

        other = await broker.park("web:Trip", lambda n: "And the hotel?", send)
        await _say(page, "/approvals")
        await expect(shown).to_have_count(1)
        # Answered elsewhere: the gate then takes the card off the pages.
        assert broker.answer(other.id, "no")
        app.cards.closed(other, "deny")
        await expect(shown).to_have_count(0)

        # A group's people choose its name, so the button leads with its key.
        group = "a" * 32
        await broker.park(group, lambda n: "Send it?", send)
        await _say(page, "/approvals")
        always = f"Always in {group} (Group aaaa)"
        await expect(shown.get_by_role("button", name=always)).to_be_visible()


async def test_the_room_never_reads_below_none_and_says_soon(cockpit: Open) -> None:
    async with cockpit() as (app, page):
        room = page.locator("#rbtn")
        width = "bar => bar.style.width"
        _composer(app)
        await expect(room).to_contain_text("30% room left")
        assert await page.locator("#rbtn .meter i").evaluate(width) == "70%"
        await room.click()
        assert await page.locator("#rm .meter i").evaluate(width) == "70%"
        await page.keyboard.press("Escape")

        _composer(app, room={"used": 500_000, "limit": 400_000})
        await expect(room).to_contain_text("0% room left")
        await expect(room).to_contain_text("Shortens soon")
        assert await page.locator("#rbtn .meter i").evaluate(width) == "100%"
        await expect(page.locator("#rbtn .meter")).to_have_class("meter low")
        _composer(app, spent=True, running="cheap", room=None)
        await expect(page.locator("#mbtn")).to_contain_text("Budget spent")
        await expect(page.locator("#mbtn")).to_contain_text("cheap")


async def test_nothing_leaks_into_another_chat_or_doubles_on_a_reconnect(
    cockpit: Open,
) -> None:
    async with cockpit() as (app, page):
        _runs(app, _run(1, "working"))
        _composer(app, model="only-main", running="only-main")
        await page.click("#bar")
        await expect(page.locator("#mbtn")).to_contain_text("only-main")

        await _go(page, "web:Trip")
        await expect(page.locator("#bar")).to_be_hidden()
        await expect(page.locator("#sheet")).to_be_hidden()
        await expect(page.locator("#mbtn")).to_contain_text("test-model")
        await _go(page, CHAT)
        await expect(page.locator("#mbtn")).to_contain_text("test-model")

        # A reconnect gets both frames again: one line, one row, and no stale one.
        await wait_for(lambda: app.hub.is_watched(CHAT))
        _runs(app, _run(1, "working"))
        await page.click("#bar")
        await page.evaluate("connect(state.current)")
        await expect(page.locator("#sheet .hp-row")).to_have_count(0)
        _runs(app, _run(1, "working"))
        _runs(app, _run(1, "working", last_message="sent again"))
        await expect(page.locator("#sheet")).to_contain_text("sent again")
        await expect(page.locator("#sheet .hp-row")).to_have_count(1)


async def test_a_squads_group_chat_has_none_of_it(cockpit: Open) -> None:
    async with cockpit() as (app, page):
        await _squads(app).insert("crew", "web:Trip", made=False, member=None)
        await page.evaluate("loadSessions()")  # the insert told no page
        _runs(app, _run(1, "working"))
        await page.click("#bar")
        await page.locator("#buflist .squad-name").click()
        await expect(page.locator("#squadpage")).to_be_visible()
        for part in ("#cbar", "#shelf", "#sheet"):
            await expect(page.locator(part)).to_be_hidden()
        await _go(page, CHAT)
        await expect(page.locator("#shelf")).to_be_visible()


async def test_a_finished_chat_shows_its_model_as_text_and_no_room(
    cockpit: Open,
) -> None:
    async with cockpit() as (app, page):
        squads = _squads(app)
        await squads.insert("crew", CHAT, made=False, member=("web:Trip", False))
        await page.evaluate("loadSessions()")
        await _go(page, "web:Trip")
        [crew] = await squads.all()
        assert app.cleanup is not None
        # A hand edit its loaded session hasn't read; a finished chat goes by the file.
        write_settings("web:Trip", "effort: high\n")
        await app.cleanup._finished.finish(crew, "web:Trip", time.time(), [], [])
        await page.evaluate("connect(state.current)")
        line = page.locator("#finished-model")
        await expect(line).to_have_text("It used test-model, high effort.")
        for part in ("#mbtn", "#rbtn", "#shelf"):
            await expect(page.locator(part)).to_be_hidden()


async def test_a_chat_that_can_only_be_read_still_shows_its_model(
    cockpit: Open,
) -> None:
    group = "0123456789abcdef0123456789abcdef"
    async with cockpit() as (app, page):
        await app.store.ensure_session(group, "imessage")
        await page.evaluate("loadSessions()")
        await _go(page, group)
        await expect(page.locator("#readonly")).to_be_visible()
        await expect(page.locator("#f")).to_be_hidden()
        await expect(page.locator("#mbtn")).to_contain_text("test-model")
        await _go(page, CHAT)
        await expect(page.locator("#f #mbtn")).to_be_visible()


async def test_a_long_line_of_subagents_keeps_its_whole_sentence(
    cockpit: Open,
) -> None:
    async with cockpit(size={"width": 900, "height": 800}) as (app, page):
        failed = [_run(n, "failed", outcome="failed") for n in (2, 3)]
        working = [_run(n, "working") for n in range(4, 9)]
        _runs(app, _run(1, "needs_ok"), *failed, *working)
        await expect(page.locator("#bar")).to_contain_text("2 didn't finish")
        cut = """(words) => words.scrollWidth > words.clientWidth
          || words.getBoundingClientRect().height > 46"""
        assert not await page.locator("#bar .words").evaluate(cut)
        marks = page.locator("#bar-marks")
        assert not await marks.evaluate("e => e.scrollWidth > e.clientWidth")


async def test_on_a_phone_every_press_has_room(cockpit: Open) -> None:
    async with cockpit(size=PHONE) as (app, page):
        _composer(app)
        _runs(
            app,
            _run(1, "needs_ok", task="long task " * 40),
            *[_run(n, "working") for n in range(2, 9)],
        )
        assert await page.evaluate(TOO_SMALL, "#cbar button, #bar") == []
        await page.click("#bar")
        await _row(page, "long task").locator(".hp-sum").click()
        assert await page.evaluate(TOO_SMALL, "#sheet button") == []
        await page.click("#shut")
        await page.click("#mbtn")
        assert await page.evaluate(TOO_SMALL, "#mm label") == []
        await page.keyboard.press("Escape")
        await page.click("#rbtn")
        assert await page.evaluate(TOO_SMALL, "#rm button") == []
        assert await page.evaluate("document.documentElement.scrollWidth") <= 390


async def test_a_turn_from_elsewhere_leaves_the_box_alone(cockpit: Open) -> None:
    async with cockpit(FakeProvider([text_turn("noted")])) as (app, page):
        await page.fill("#input", "half a thought")
        await page.click("#mbtn")
        await app.dispatcher.handle(
            Message(channel="web", sender="owner", thread_key=CHAT, text="hello")
        )
        await expect(page.locator("#rbtn")).to_contain_text("% room left")
        await expect(page.locator("#mm")).to_be_visible()
        await expect(page.locator("#input")).to_have_value("half a thought")
