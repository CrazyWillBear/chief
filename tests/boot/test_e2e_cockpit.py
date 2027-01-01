"""Browser e2e capstone for the live cockpit (#268, PRD #260).

The one place the shipped JS (`/app.js`) is exercised for real: a real daemon
booted on localhost with only the LLM stubbed (the scripted ``FakeProvider``),
driven through Chromium. It proves the whole cockpit chain end to end —
real dispatcher → session → observer hub → SSE → the client rendering in the
browser — plus the two owner-facing controls (the stream-policy toggle and the
reply-from-web send guard).

Opt-in: marked ``browser`` (excluded from the default suite via pyproject's
``addopts``), run in its own CI job. Needs ``playwright install chromium``.
"""

import asyncio
from collections.abc import AsyncIterator
from pathlib import Path

import pytest
from playwright.async_api import Locator, Page, Route, async_playwright, expect

from chief.adapters.base import Message
from chief.boot.app import App, build_app
from chief.config import Config
from chief.entrypoint import report_restart
from chief.policy import RICH
from chief.provider.base import Completion, ToolCall
from chief.restart.notice import RestartNotice, write_restart_notice
from tests.boot.browser import PASSWORD, free_port, login, wait_for, wait_served
from tests.fakes import CapturingAdapter, FakeProvider, text_turn

pytestmark = [pytest.mark.browser, pytest.mark.timeout(120)]

PEER = "+15551234567"  # an external 1:1 iMessage thread (a non-owner audience)


@pytest.fixture
async def cockpit(
    tmp_path: Path, sock_path: Path
) -> AsyncIterator[tuple[App, str, CapturingAdapter, FakeProvider]]:
    """A live daemon serving the web UI on localhost, with a scripted model and
    a captured iMessage origin. Yields (app, base_url, imessage
    device, model)."""
    port = free_port()
    # cli/imessage both stream RICH so a tapped browser sees deltas + tool ticks;
    # imessage's RICH send_guard drives the reply-from-web confirm on PEER.
    config = Config(
        models={"default": "test-model"},
        db_path=tmp_path / "chief.db",
        socket_path=sock_path,
        web_password=PASSWORD,
        web_host="127.0.0.1",
        web_port=port,
        stream_channel_defaults={"cli": RICH, "imessage": RICH},
    )
    provider = FakeProvider(
        [
            # cli:home wake — a read_file tool call, then the summary text.
            [
                Completion(
                    text="",
                    tool_calls=(
                        ToolCall(
                            id="c1",
                            name="read_file",
                            arguments={"path": "packages/build-imessage/manifest.yaml"},
                        ),
                    ),
                )
            ],
            text_turn("read the manifest"),
            text_turn("on my way"),  # the guarded reply-from-web send
            text_turn("will do"),  # the send after the guard is toggled off
            text_turn("first answer"),  # a reply that a second message interrupts
            text_turn("second answer"),
        ]
    )
    app = await build_app(config, provider=provider)
    device = CapturingAdapter("imessage")
    app.dispatcher.register(device)
    await app.start()
    await app.store.ensure_session("cli:home", "cli")
    await app.store.ensure_session(PEER, "imessage")
    base_url = f"http://127.0.0.1:{port}"
    await wait_served(base_url)
    try:
        yield app, base_url, device, provider
    finally:
        await app.stop()


async def _focus(page: Page, app: App, title: str) -> None:
    """Click a chat and wait until its SSE tap is live on the server."""
    await page.locator("#buflist li", has_text=title).first.click()
    thread = "web:main" if title == "Main" else title
    await wait_for(lambda: app.hub.is_watched(thread))


async def test_cockpit_live_mirror_tools_and_controls(
    cockpit: tuple[App, str, CapturingAdapter, FakeProvider],
) -> None:
    app, base_url, device, provider = cockpit
    async with async_playwright() as pw:
        browser = await pw.chromium.launch()
        page = await browser.new_page()
        dialog = page.locator("#ask")

        # AC: login.
        await login(page, base_url)

        # AC: a non-web turn mirrors live into the focused buffer, its tool tick
        # renders as a step, and opening that shows the args + output.
        await _focus(page, app, "cli:home")
        await app.dispatcher.handle(
            Message(channel="cli", sender="system", thread_key="cli:home", text="ping")
        )
        log = page.locator("#log")
        await expect(log.locator(".msg.owner", has_text="ping")).to_be_visible()
        steps = log.locator(".steps", has_text="Read a file")
        await expect(steps).to_be_visible()
        await expect(
            log.locator(".msg.chief", has_text="read the manifest")
        ).to_be_visible()

        # A lone step opens with its group and lazy-fetches the args + output.
        await steps.locator("summary").first.click()
        await expect(steps.locator("dd")).to_have_text(
            "packages/build-imessage/manifest.yaml"
        )
        await expect(steps.locator(".result")).not_to_be_empty()

        # AC: the reply-from-web send guard confirms before typing into a
        # non-owner thread — and the reply stays in the cockpit, never sent to
        # the non-owner (PRD #308's non-owner output rule).
        await _focus(page, app, PEER)
        # Another chat opening while the guard asks sends nothing and keeps the draft.
        await page.fill("#input", "you around?")
        await page.press("#input", "Enter")
        await expect(dialog).to_contain_text(PEER)
        await page.evaluate("showChat('cli:home')")
        await dialog.get_by_role("button", name="Send to chief").click()
        await expect(dialog).to_be_hidden()
        await _focus(page, app, PEER)
        await expect(page.locator("#input")).to_have_value("you around?")
        await expect(log.locator(".msg.owner", has_text="you around?")).to_have_count(0)

        await page.press("#input", "Enter")
        await expect(dialog).to_contain_text(PEER)
        await expect(dialog).to_contain_text("iMessage")
        await dialog.get_by_role("button", name="Send to chief").click()
        await expect(log.locator(".msg.chief", has_text="on my way")).to_be_visible()
        assert device.sent == []

        # AC: a stream-policy toggle changes live behavior — turning the send
        # guard off means the next send dispatches with no confirm at all.
        await page.click("#policy-btn")
        await expect(page.locator("#pol-guard")).to_be_checked()  # read by now
        await page.uncheck("#pol-guard")
        await _wait_guard_cleared(page)
        await page.keyboard.press("Escape")
        await page.fill("#input", "later then")
        await page.press("#input", "Enter")
        await expect(log.locator(".msg.chief", has_text="will do")).to_be_visible()
        assert device.sent == []
        await expect(dialog).to_be_hidden()  # no second confirm: the guard is off

        # A message sent during a reply waits its turn, until Ctrl+Enter hands it
        # to the running reply.
        await _focus(page, app, "Main")
        provider.entered.clear()
        provider.gate = asyncio.Event()
        await page.fill("#input", "start")
        await page.press("#input", "Enter")
        await provider.entered.wait()
        await page.fill("#input", "one more thing")
        await page.press("#input", "Enter")
        waiting = page.locator("#queued .pending")
        await expect(waiting).to_contain_text("Ctrl+Enter to send now")
        await page.press("#input", "Control+Enter")
        await expect(waiting).to_contain_text("Chief will see this next")
        provider.gate.set()
        await expect(
            log.locator(".msg.chief", has_text="second answer")
        ).to_be_visible()
        await expect(waiting).to_have_count(0)
        await expect(log.locator(".msg.owner")).to_have_count(2)

        await browser.close()


async def test_a_restart_notice_recorded_later_shows_once(
    cockpit: tuple[App, str, CapturingAdapter, FakeProvider], tmp_path: Path
) -> None:
    app, base_url, _device, _provider = cockpit
    async with async_playwright() as pw:
        browser = await pw.chromium.launch()
        page = await browser.new_page()
        await login(page, base_url)
        await _focus(page, app, "Main")
        # The thread's boot resume is still running: the notice is live only.
        app.dispatcher.hold(["web:main"])
        write_restart_notice(tmp_path, RestartNotice("web", "web:main"))
        reporting = asyncio.create_task(report_restart(app, tmp_path))
        shown = page.locator("#log .msg.chief", has_text="restart success")
        unstored = page.locator("#log .msg.chief.eph", has_text="restart success")
        await expect(unstored).to_have_count(1)

        app.dispatcher.release("web:main")
        await reporting
        await expect(unstored).to_have_count(0)
        await expect(shown).to_have_count(1)
        await page.reload()
        await expect(shown).to_have_count(1)
        await browser.close()


async def test_a_live_notice_that_arrives_while_history_loads_outlives_a_chat_switch(
    cockpit: tuple[App, str, CapturingAdapter, FakeProvider],
) -> None:
    app, base_url, _device, _provider = cockpit
    load = asyncio.Event()

    async def slow_history(route: Route) -> None:
        await load.wait()
        await route.continue_()

    async with async_playwright() as pw:
        browser = await pw.chromium.launch()
        page = await browser.new_page()
        await page.route("**/history?*", slow_history)
        await login(page, base_url)
        await _focus(page, app, "Main")
        await app.dispatcher.send_notice("web", "web:main", "back up")
        await page.wait_for_function("held?.some((f) => f.type === 'final')")
        load.set()

        unstored = page.locator("#log .msg.chief.eph", has_text="back up")
        await expect(unstored).to_have_count(1)
        await _focus(page, app, "cli:home")
        await expect(unstored).to_have_count(0)
        await _focus(page, app, "Main")
        await expect(unstored).to_have_count(1)
        await browser.close()


async def test_cockpit_pinned_chats_stay_on_top(
    cockpit: tuple[App, str, CapturingAdapter, FakeProvider],
) -> None:
    app, base_url, _, _ = cockpit
    await app.store.ensure_session("web:alpha", "web")
    await app.store.ensure_session("web:beta", "web")
    async with async_playwright() as pw:
        browser = await pw.chromium.launch()
        context = await browser.new_context()
        page = await context.new_page()
        await login(page, base_url)
        other = await context.new_page()
        await other.goto(base_url)
        names = page.locator("#buflist .name")
        usual = ["beta", "alpha", PEER, "cli:home", "Main"]
        await expect(names).to_have_text(usual)
        await expect(other.locator("#buflist .name")).to_have_text(usual)
        # An unsent chat has nothing stored to pin.
        await page.click("#newbuf")
        await expect(page.locator("#buflist li")).to_have_count(6)
        await expect(_button(page, "Pin New chat")).to_have_count(0)
        await page.reload()
        await expect(names).to_have_text(usual)

        # Pinned chats lead at once, in their usual order among themselves.
        await _button(page, f"Pin {PEER}").click()
        await expect(names).to_have_text([PEER, "beta", "alpha", "cli:home", "Main"])
        await _button(page, "Pin alpha").click()
        pinned = ["alpha", PEER, "beta", "cli:home", "Main"]
        await expect(names).to_have_text(pinned)
        await expect(other.locator("#buflist .name")).to_have_text(pinned)
        await expect(page.locator("#buflist li.pinned")).to_have_count(2)
        await expect(_button(page, "Unpin alpha")).to_have_css("opacity", "0.75")

        # Activity in an unpinned chat tops the unpinned ones only.
        await app.dispatcher.handle(
            Message(channel="cli", sender="system", thread_key="cli:home", text="ping")
        )
        busy = ["alpha", PEER, "cli:home", "beta", "Main"]
        await expect(names).to_have_text(busy)
        await page.keyboard.press("Alt+1")
        await expect(page.locator("#title")).to_have_text("alpha")

        await page.reload()
        await expect(names).to_have_text(busy)

        # Unpinning puts a chat back where its activity places it, everywhere.
        await _button(page, "Unpin alpha").click()
        unpinned = [PEER, "cli:home", "beta", "alpha", "Main"]
        await expect(names).to_have_text(unpinned)
        await expect(other.locator("#buflist .name")).to_have_text(unpinned)
        await page.reload()
        await expect(names).to_have_text(unpinned)

        # By keyboard: tabbed to as it sits on the row, and it keeps focus as
        # the row moves.
        await page.locator("#buflist li", has_text="beta").locator(".open").focus()
        await page.keyboard.press("Tab")
        await expect(_button(page, "Delete beta")).to_be_focused()
        await page.keyboard.press("Tab")
        await expect(_button(page, "Pin beta")).to_be_focused()
        await page.keyboard.press("Enter")
        await expect(names).to_have_text(["beta", PEER, "cli:home", "alpha", "Main"])
        await expect(_button(page, "Unpin beta")).to_be_focused()
        await page.keyboard.press("Space")
        await expect(names).to_have_text(unpinned)
        await expect(_button(page, "Pin beta")).to_be_focused()

        # In the narrow-screen drawer, which stays open.
        await page.set_viewport_size({"width": 390, "height": 800})
        await page.click("#menu")
        await _button(page, "Pin alpha").click()
        await expect(names).to_have_text(["alpha", PEER, "cli:home", "beta", "Main"])
        await expect(page.locator("body")).to_have_class("drawer")

        await browser.close()


async def test_a_squad_members_chat_takes_messages_and_replies_in_it(
    cockpit: tuple[App, str, CapturingAdapter, FakeProvider],
) -> None:
    app, base_url, _, provider = cockpit
    provider.route("hello helper", [text_turn("hi from helper")])
    await app.store.ensure_session("web:boss", "web")
    await app.store.ensure_session("web:helper", "web")
    async with async_playwright() as pw:
        browser = await pw.chromium.launch()
        page = await browser.new_page()
        await login(page, base_url)
        box = page.locator("#input")
        log = page.locator("#log")

        async def say(text: str) -> None:
            await box.fill(text)
            await box.press("Enter")

        await page.locator("#buflist li", has_text="helper").first.click()
        await wait_for(lambda: app.hub.is_watched("web:helper"))
        await say("/squad new site --leader boss")
        await expect(log).to_contain_text("squad site created")
        await say("/squad add site helper")
        await expect(page.locator("#buflist li", has_text="site")).to_have_count(1)

        # A member's chat takes what Will types, and its reply lands here.
        await say("hello helper")
        await expect(log).to_contain_text("hi from helper")
        await expect(page.locator("#viewonly")).to_have_count(0)
        await expect(box).to_be_enabled()
        await expect(box).to_have_attribute("placeholder", "Message chief")

        await browser.close()


def _button(page: Page, name: str) -> Locator:
    return page.get_by_role("button", name=name, exact=True)


async def _overflow(page: Page) -> int:
    """How far the document itself can scroll: only the panes should."""
    return int(
        await page.evaluate("document.documentElement.scrollHeight - innerHeight")
    )


async def test_the_page_is_never_taller_than_the_window(
    cockpit: tuple[App, str, CapturingAdapter, FakeProvider],
) -> None:
    app, base_url, _, _ = cockpit
    async with async_playwright() as pw:
        browser = await pw.chromium.launch()
        pages = [
            await browser.new_page(viewport={"width": width, "height": height})
            for width, height in ((1280, 720), (390, 844))  # desktop, phone
        ]
        for page in pages:
            await login(page, base_url)
            await expect(page.locator(".empty")).to_be_visible()
            assert await _overflow(page) == 0

        await app.store.ensure_session("web:main", "web")
        await app.store.append(
            "web:main",
            [
                {"role": role, "content": f"{role} {n}"}
                for n in range(40)
                for role in ("user", "assistant")
            ],
        )
        for page in pages:
            await page.reload()
            last = page.locator("#log .msg", has_text="assistant 39")
            await expect(last).to_be_in_viewport()
            await expect(page.locator("#input")).to_be_in_viewport()
            assert await _overflow(page) == 0

        await browser.close()


async def _wait_guard_cleared(page: Page) -> None:
    """Wait until the client's cached row for the focused thread has dropped its
    send guard (the /policy POST + /sessions refresh have landed)."""
    for _ in range(500):
        guarded = await page.evaluate(
            "() => { const s = state.sessions.find("
            "x => x.thread === state.current); return s && s.send_guard; }"
        )
        if not guarded:
            return
        await asyncio.sleep(0.02)
    raise AssertionError("send guard never cleared client-side")
