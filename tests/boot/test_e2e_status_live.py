"""Browser e2e for a chat's status over its life (#495): turns, cards, subagents, a
stopped squad, a clear and a restart, with the open page's status compared with the
server's at every step. Only the LLM is stubbed. Opt-in: marked ``browser`` like the
other e2e tests.
"""

import asyncio
import json
from pathlib import Path

import pytest
from playwright.async_api import Browser, Locator, Page, Route, expect

from chief.adapters.base import SYSTEM, Message
from chief.boot.app import App
from chief.provider.base import ProviderError
from tests.boot.browser import live_config, serving, wait_for
from tests.boot.test_e2e_squads import (
    _crew,
    _seed,
    _squads,
    browser,
    live,
    provider,
    signed_in,
)
from tests.fakes import FakeProvider, text_turn, tool_turn
from tests.subagents.test_subagents_async import AGENT_MD, SUB_PROMPT, spawn

__all__ = ["browser", "live", "provider"]  # fixtures

pytestmark = [
    pytest.mark.browser,
    pytest.mark.timeout(120),
    pytest.mark.asyncio(loop_scope="module"),  # the loop its Chromium runs on
]

ALPHA, BETA = "web:alpha", "web:beta"
CARDS = [tool_turn("write_file", {"path": "probe.txt", "content": "hi"})]


def _chat(page: Page, thread: str) -> Locator:
    """A chat's row, by its key: another row's words may hold this one's name."""
    return page.locator(f'#buflist li[data-thread="{thread}"]')


async def _agrees_on(
    page: Page, base_url: str, status: str, reason: str = "", thread: str = ALPHA
) -> None:
    """Wait until the page and the server both give a chat this status.

    The page is only watched: asking it to reload its list would hide a missed frame.
    It may trail the server, as it holds Working back for a second, but not for good.
    """
    said: tuple[object, object] | None = None
    try:
        async with asyncio.timeout(15):
            while True:
                rows = await (await page.request.get(f"{base_url}/sessions")).json()
                server = next(
                    {"status": row["status"], "reason": row["reason"]}
                    for row in rows
                    if row["thread"] == thread
                )
                shown = await page.evaluate(
                    "(tk) => { const st = statusOf[tk];"
                    " return st && {status: st.status, reason: st.reason}; }",
                    thread,
                )
                said = shown, server
                if shown == server and server["status"] == status:
                    break
                await asyncio.sleep(0.05)
    except TimeoutError:
        raise AssertionError(
            f"no {status} for {thread}: page, server = {said}"
        ) from None
    assert reason in server["reason"]
    icon = _chat(page, thread).locator(".icon")
    await expect(icon).to_have_attribute("data-status", status)


async def _called(provider: FakeProvider, times: int) -> None:
    """Wait until alpha's turns have called the model this often."""
    await wait_for(
        lambda: sum("PING" in json.dumps(call) for call in provider.calls) == times
    )


async def _send(page: Page, base_url: str, text: str) -> None:
    """Send alpha the owner's text, while whichever chat is on screen stays there."""
    sent = await page.request.post(
        f"{base_url}/send", data={"thread": ALPHA, "text": text}
    )
    assert sent.ok


async def _refuse(page: Page, thread: str) -> None:
    """Open a chat and turn down the card it shows."""
    await _chat(page, thread).locator(".open").click()
    await page.get_by_role("button", name="Don\u2019t allow").click()


async def test_the_page_and_the_server_agree_through_turns_an_error_and_a_restart(
    tmp_path: Path, sock_path: Path, browser: Browser, provider: FakeProvider
) -> None:
    config = live_config(tmp_path, sock_path)
    provider.route(
        "PING", [text_turn("one"), ProviderError("proxy down"), text_turn("two")]
    )
    gate = provider.gate = asyncio.Event()  # holds each turn at the model until set

    async with serving(config, provider) as (app, base_url):
        await app.store.ensure_session(ALPHA, "web")
        page = await signed_in(browser, base_url)
        await _agrees_on(page, base_url, "idle")
        await _send(page, base_url, "PING")
        await _agrees_on(page, base_url, "working")
        gate.set()
        await _agrees_on(page, base_url, "idle")
        await _send(page, base_url, "PING")
        await _agrees_on(page, base_url, "error", "proxy down")

    # Dropped while the daemon is down: only what the next one says can bring it back.
    await expect(page.locator("#conn-label")).not_to_have_text("Connected")
    await page.evaluate("(tk) => forgetStatus(tk)", ALPHA)
    gate.clear()
    async with serving(config, provider):
        await _agrees_on(page, base_url, "error", "proxy down")
        await _send(page, base_url, "PING")
        await _agrees_on(page, base_url, "working")
        gate.set()
        await _agrees_on(page, base_url, "idle")


async def test_a_card_marks_its_chat_until_it_is_answered(
    live: tuple[App, str], browser: Browser, provider: FakeProvider
) -> None:
    app, base_url = live
    await _seed(app, ALPHA)
    provider.route("PING", [*CARDS, text_turn("asked"), text_turn("ok")])
    page = await signed_in(browser, base_url)
    await _agrees_on(page, base_url, "idle")
    await _send(page, base_url, "PING")
    await _agrees_on(page, base_url, "needs_you", "write_file")
    await _refuse(page, ALPHA)
    await _called(provider, 3)  # the refusal wakes alpha for one more turn
    await _agrees_on(page, base_url, "idle")


@pytest.mark.parametrize("through", ["leader", "proxy"])
async def test_a_card_shown_in_another_chat_marks_that_one_and_the_asker_waits(
    live: tuple[App, str], browser: Browser, provider: FakeProvider, through: str
) -> None:
    app, base_url = live
    await _seed(app, ALPHA, BETA)
    if through == "leader":
        await _crew(app)  # led by beta, where alpha's cards show
    else:  # no squads frame reloads the list here: only the status frames say it
        await _squads(app).set_proxy(ALPHA, BETA)
    provider.route("PING", [*CARDS, text_turn("asked"), text_turn("ok")])
    provider.route("Your role: leader", [text_turn("noted")] * 5)
    page = await signed_in(browser, base_url)
    await _agrees_on(page, base_url, "idle", thread=BETA)
    # A member takes no text from the owner, so a wake starts its turn.
    await app.dispatcher.handle(Message("web", SYSTEM, ALPHA, "PING"))
    await _agrees_on(page, base_url, "needs_you", "write_file", BETA)
    await _agrees_on(page, base_url, "waiting", "for your answer in beta")
    await _refuse(page, BETA)
    await _called(provider, 3)
    await _agrees_on(page, base_url, "idle", thread=BETA)
    await _agrees_on(page, base_url, "idle")


async def test_a_stopped_squads_members_say_so_until_it_resumes(
    live: tuple[App, str], browser: Browser, provider: FakeProvider
) -> None:
    app, base_url = live
    provider.route("Your role: leader", [text_turn("noted")] * 5)
    await _seed(app, ALPHA, BETA)
    await _crew(app)
    page = await signed_in(browser, base_url)
    await _agrees_on(page, base_url, "idle")
    for action, status in (("stop", "stopped"), ("resume", "idle")):
        done = await page.request.post(
            f"{base_url}/squads/{action}", data={"squad": "crew"}
        )
        assert done.ok
        await _agrees_on(page, base_url, status)
        await _agrees_on(page, base_url, "idle", thread=BETA)  # its leader runs on


async def test_the_squad_page_says_of_a_session_what_the_sidebar_says(
    live: tuple[App, str], browser: Browser
) -> None:
    app, base_url = live
    await _seed(app, ALPHA, BETA)
    await _crew(app)
    page = await signed_in(browser, base_url)
    await page.locator("#buflist li.squad .squad-name").click()
    states = page.locator("#sp-members .sp-state")
    sidebar = _chat(page, ALPHA).locator(".icon .sr")
    session = await app.cleanup._manager.get_or_create(ALPHA, "web")

    async def both_say(words: str) -> None:
        await expect(sidebar).to_have_text(words)
        # Read at once: the page may not trail the sidebar.
        assert await states.all_text_contents() == ["Idle", words]

    await expect(states).to_have_count(2)
    await both_say("Idle")
    # Each of these reaches the page as a status frame and nothing else.
    await app.statuses.turn_stopped(ALPHA, "error: proxy down", True)
    await both_say("Error: proxy down")
    await app.statuses.turn_started(ALPHA)
    await both_say("Idle")
    await session.lock.acquire()
    await both_say("Working")
    session.lock.release()
    await both_say("Idle")


async def test_a_squad_read_held_across_a_status_push_does_not_undo_it(
    live: tuple[App, str], browser: Browser
) -> None:
    app, base_url = live
    await _seed(app, ALPHA, BETA)
    await _crew(app)
    page = await signed_in(browser, base_url)
    await page.locator("#buflist li.squad .squad-name").click()
    state = page.locator("#sp-members .sp-state").nth(1)
    await expect(state).to_have_text("Idle")
    await expect(page.locator("#conn-label")).to_have_text("Connected")
    await page.evaluate("sessionsLoad")
    fetched, release = asyncio.Event(), asyncio.Event()
    reads = 0

    async def hold_the_first(route: Route) -> None:
        nonlocal reads
        reads += 1
        answer = await route.fetch()
        if reads == 1:  # this answer predates the error pushed below
            fetched.set()
            await release.wait()
        await route.fulfill(response=answer)

    await page.route("**/squads/page?*", hold_the_first)
    await page.evaluate("void (window.read = refreshPage())")
    await fetched.wait()
    await app.statuses.turn_stopped(ALPHA, "error: proxy down", True)
    await expect(state).to_have_text("Error: proxy down")
    release.set()
    await page.evaluate("window.read")
    assert reads == 2
    await expect(state).to_have_text("Error: proxy down")


async def test_a_chat_waits_while_its_subagent_runs(
    tmp_path: Path, sock_path: Path, browser: Browser, provider: FakeProvider
) -> None:
    agents = tmp_path / "agents"
    agents.mkdir()
    (agents / "researcher.md").write_text(AGENT_MD)
    config = live_config(
        tmp_path, sock_path, agents_dir=agents, gate_approved=("spawn_agent",)
    )
    hold = asyncio.Event()
    provider.route(SUB_PROMPT, [text_turn("found it")], hold=hold)
    provider.route("PING", [spawn(), text_turn("on it"), text_turn("thanks")])
    async with serving(config, provider) as (app, base_url):
        await _seed(app, ALPHA)
        page = await signed_in(browser, base_url)
        await _agrees_on(page, base_url, "idle")
        await _send(page, base_url, "PING")
        await _agrees_on(page, base_url, "waiting", "its subagents are running")
        hold.set()
        await _called(provider, 3)  # the result wakes alpha for one more turn
        await _agrees_on(page, base_url, "idle")


async def test_clearing_a_chat_takes_its_error_away(
    live: tuple[App, str], browser: Browser, provider: FakeProvider
) -> None:
    app, base_url = live
    await _seed(app, ALPHA)
    provider.route("PING", [ProviderError("proxy down")])
    page = await signed_in(browser, base_url)
    await _send(page, base_url, "PING")
    await _agrees_on(page, base_url, "error", "proxy down")
    await _send(page, base_url, "/clear")
    await _agrees_on(page, base_url, "idle")
