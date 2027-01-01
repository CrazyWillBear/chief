"""Browser e2e for the squad page's group chat (#496): "@" completion, whom a message
will wake, marked names, live posts and who is working on an answer; and how its
messages look in a session's own chat. Only the LLM is stubbed. Opt-in:
marked ``browser`` like the other e2e tests.
"""

import asyncio

import pytest
from playwright.async_api import Browser, Page, Route, expect

from chief.adapters.base import SYSTEM, Message
from chief.boot.app import App
from chief.recipients import Recipients
from tests.boot.browser import login
from tests.boot.test_e2e_squads import (
    _crew,
    _posts,
    _row,
    _seed,
    _squad,
    _squads,
    browser,
    live,
    provider,
    signed_in,
)
from tests.fakes import FakeProvider, text_turn, tool_turn
from tests.peers.test_peers import owner
from tests.squads.test_board_daemon import at_call, let_through
from tests.squads.test_squad_daemon import on_web

__all__ = ["browser", "live", "provider"]  # fixtures

pytestmark = [
    pytest.mark.browser,
    pytest.mark.timeout(120),
    pytest.mark.asyncio(loop_scope="module"),  # the loop its Chromium runs on
]

ALPHA, BETA, GAMMA = "web:alpha", "web:beta", "web:gamma ray"


async def _open_crew(app: App, page: Page) -> None:
    """Store crew, led by beta, with alpha and "gamma ray", and open its page."""
    await _seed(app, ALPHA, BETA, GAMMA)
    await _crew(app)
    [crew] = await _squads(app).all()
    await _squads(app).add_member(crew.id, GAMMA, made=False)
    await page.evaluate("void loadSessions()")
    await _open_page(page)


async def _open_page(page: Page) -> None:
    await _squad(page, "crew").locator(".squad-name").click()
    await expect(page.locator("#sp-members li")).to_have_count(3)


async def _shows_working(page: Page, thread: str) -> None:
    icon = page.locator(f'#buflist li[data-thread="{thread}"] .icon')
    await expect(icon).to_have_attribute("data-status", "working")


async def _reload(page: Page) -> None:
    """Load the whole page anew, and crew's page in it."""
    await page.reload()
    await _open_page(page)


async def test_the_squad_page_calls_its_posts_the_group_chat(
    live: tuple[App, str], browser: Browser
) -> None:
    app, base_url = live
    page = await signed_in(browser, base_url)
    await _open_crew(app, page)
    await expect(page.get_by_role("region", name="Group chat")).to_be_visible()
    box = page.get_by_role("textbox", name="Message squad crew")
    await expect(box).to_be_focused()
    await expect(page.locator("#scroll")).to_be_hidden()


async def test_typing_an_at_sign_offers_the_squads_names_by_keyboard(
    live: tuple[App, str], browser: Browser
) -> None:
    app, base_url = live
    page = await signed_in(browser, base_url)
    await _open_crew(app, page)
    box, names = page.locator("#input"), page.locator("#sp-names")
    lit = names.locator(".sel")

    await box.press_sequentially("ask @")
    await expect(names.locator("li")).to_have_text(
        ["beta", "alpha", "gamma ray", "everyone"]
    )
    await expect(lit).to_have_text("beta")
    await box.press("ArrowDown")
    await expect(lit).to_have_text("alpha")
    await box.press("ArrowUp")
    await box.press("ArrowUp")
    await expect(lit).to_have_text("everyone")

    await box.press_sequentially("ga")
    await expect(names.locator("li")).to_have_text(["gamma ray"])
    await box.press("Enter")
    await expect(box).to_have_value("ask @gamma ray ")
    await expect(names).to_be_hidden()

    await box.press_sequentially("and @al")
    await expect(lit).to_have_text("alpha")
    await box.press("Tab")
    await expect(box).to_have_value("ask @gamma ray and @alpha ")
    await expect(box).to_be_focused()

    await box.press_sequentially("@b")
    await expect(names).to_be_visible()
    await box.press("Escape")
    await expect(names).to_be_hidden()
    await box.press("Shift+Enter")  # a new line, as in a chat
    await expect(box).to_have_value("ask @gamma ray and @alpha @b\n")


async def test_a_name_is_completed_in_the_middle_of_a_message(
    live: tuple[App, str], browser: Browser
) -> None:
    app, base_url = live
    page = await signed_in(browser, base_url)
    await _open_crew(app, page)
    box = page.locator("#input")
    await box.fill("ask  first")
    await box.press("Home")
    for _ in "ask ":
        await box.press("ArrowRight")
    await box.press_sequentially("@al")
    await box.press("Enter")
    await expect(box).to_have_value("ask @alpha  first")
    await box.press_sequentially("now")
    await expect(box).to_have_value("ask @alpha now first")


async def test_on_a_phone_a_tap_picks_a_name(
    live: tuple[App, str], browser: Browser
) -> None:
    app, base_url = live
    phone = await browser.new_context(
        viewport={"width": 390, "height": 700}, has_touch=True, is_mobile=True
    )
    page = await phone.new_page()
    await login(page, base_url)
    await page.locator("#menu").tap()
    await _open_crew(app, page)
    box = page.locator("#input")
    await box.tap()
    await box.press_sequentially("@")
    await page.locator("#sp-names li", has_text="gamma ray").tap()
    await expect(box).to_have_value("@gamma ray ")
    await expect(box).to_be_focused()
    await expect(page.locator("#sp-names")).to_be_hidden()
    assert await page.evaluate("document.documentElement.scrollWidth <= innerWidth")


async def test_older_posts_load_on_scrolling_up_and_new_ones_follow_from_the_end(
    live: tuple[App, str], browser: Browser
) -> None:
    app, base_url = live
    await _seed(app, ALPHA, BETA)
    await _crew(app)
    await _posts(app, *((ALPHA, f"post {n}") for n in range(80)))
    page = await signed_in(browser, base_url)
    await _squad(page, "crew").locator(".squad-name").click()
    posts, box = page.locator("#sp-posts li"), page.locator("#squadpage")
    await expect(posts).to_have_count(50)
    at_end = "e => e.scrollHeight - e.scrollTop - e.clientHeight < 48"
    assert await box.evaluate(at_end)

    # Let the reads a page makes as it opens land, so none moves the view mid-scroll.
    await expect(page.locator("#conn-label")).to_have_text("Connected")
    await page.evaluate("sessionsLoad")
    await page.wait_for_function("!pageFlight")

    # The post at the top of the view stays where it was as older ones come in.
    first = posts.filter(has_text="post 30")
    await box.evaluate("e => { e.scrollTop = 100; }")
    before = await first.bounding_box()
    await expect(posts).to_have_count(80)
    after = await first.bounding_box()
    assert before and after
    assert after["y"] == pytest.approx(before["y"], abs=1)

    jump = page.locator("#sp-jump")
    await expect(jump).to_be_hidden()
    await _posts(app, (ALPHA, "news"))
    await page.evaluate("refreshPage()")
    await expect(posts.last).to_contain_text("news")
    await expect(jump).to_be_visible()
    assert not await box.evaluate(at_end)

    await jump.click()
    assert await box.evaluate(at_end)
    await expect(jump).to_be_hidden()
    await _posts(app, (ALPHA, "more news"))
    await page.evaluate("refreshPage()")
    await expect(posts.last).to_contain_text("more news")
    assert await box.evaluate(at_end)


async def test_unsent_text_stays_with_its_chat_or_its_group_chat(
    live: tuple[App, str], browser: Browser
) -> None:
    app, base_url = live
    await _seed(app, ALPHA, BETA)
    await _crew(app)
    page = await signed_in(browser, base_url)
    alpha, crew = _row(page, "alpha").locator(".open"), _squad(page, "crew")
    box = page.locator("#input")
    await alpha.click()
    await box.fill("for alpha alone")

    await crew.locator(".squad-name").click()
    await expect(box).to_have_value("")
    await box.fill("for the group")
    await alpha.click()
    await expect(box).to_have_value("for alpha alone")
    await crew.locator(".squad-name").click()
    await expect(box).to_have_value("for the group")

    async def refuse(route: Route) -> None:
        await route.fulfill(status=409, body="not now")

    await page.route("**/squads/post", refuse)
    await box.press("Enter")
    await expect(page.locator("#toast")).to_have_text("Not sent: not now")
    await expect(box).to_have_value("for the group")


async def test_a_squad_whose_members_cant_talk_opens_its_leaders_chat(
    live: tuple[App, str], browser: Browser, provider: FakeProvider
) -> None:
    app, base_url = live
    await _seed(app, ALPHA, BETA)
    await _crew(app)
    [crew] = await _squads(app).all()
    await _squads(app).set_members_talk(crew.id, False)
    provider.route("LEAD-ME", [text_turn("on it")])
    page = await signed_in(browser, base_url)
    await _row(page, "alpha").locator(".open").click()

    await _squad(page, "crew").locator(".squad-name").click()

    title, box = page.locator("#title"), page.locator("#input")
    await expect(title).to_have_text("Squad crew")
    await expect(page.locator("#squadpage")).to_be_hidden()
    await expect(box).to_have_accessible_name("Message beta, who leads crew")
    await expect(box).to_be_focused()
    await expect(page.locator("#sp-wakes")).to_contain_text(
        "Goes to beta, who leads crew."
    )
    await page.locator("#policy-btn").click()
    await expect(page.locator("#cp-title")).to_have_text("Squad crew")
    await expect(page.locator("#cp-squad")).to_be_visible()

    await box.fill("LEAD-ME")
    await box.press("Enter")
    await expect(page.locator("#log .msg.chief")).to_have_text("Chief: on it")

    await page.locator("#sp-stop").click()  # what waits shows here too
    await expect(page.locator("#sp-stopped")).to_be_visible()

    await _row(page, "beta").locator(".open").click()
    await expect(title).to_have_text("beta")
    await expect(box).to_have_accessible_name("Message")
    await expect(page.locator("#sp-wakes")).to_be_empty()
    await expect(page.locator("#cp-title")).to_have_text("beta")
    await expect(page.locator("#log .msg.chief")).to_have_text("Chief: on it")

    # A new leader and a delete are followed while the squad is open.
    await _squad(page, "crew").locator(".squad-name").click()
    reply = await page.request.post(
        f"{base_url}/squads/leader", data={"squad": "crew", "session": "alpha"}
    )
    assert reply.ok
    await expect(box).to_have_accessible_name("Message alpha, who leads crew")
    reply = await page.request.post(f"{base_url}/squads/delete", data={"squad": "crew"})
    assert reply.ok
    await expect(title).to_have_text("alpha")
    await expect(box).to_have_accessible_name("Message")
    await expect(page.locator("#cp-title")).to_have_text("alpha")


async def test_the_composer_still_completes_a_slash_command(
    live: tuple[App, str], browser: Browser
) -> None:
    """It shares its popup with the group chat's box."""
    _, base_url = live
    page = await signed_in(browser, base_url)
    box, commands = page.locator("#input"), page.locator("#complete")
    await box.press_sequentially("/mod")
    await expect(commands.locator("li")).to_have_text(["/model", "/model-global"])
    await box.press("ArrowDown")
    await expect(commands.locator(".sel")).to_have_text("/model-global")
    await box.press("Tab")
    await expect(box).to_have_value("/model-global ")
    await box.fill("/mod")
    await box.press("Enter")  # completes, and sends nothing yet
    await expect(box).to_have_value("/model ")
    await expect(commands).to_be_hidden()
    await box.fill("/mod")
    await commands.locator("li", has_text="/model-global").click()
    await expect(box).to_have_value("/model-global ")
    await box.fill("/mod")
    await box.press("Escape")
    await expect(commands).to_be_hidden()
    await box.fill("/model")
    await box.press("Enter")  # typed in full: sent
    await expect(page.locator("#log .msg.owner")).to_have_text(["You: /model"])


async def test_the_box_says_who_a_message_will_wake_before_it_is_sent(
    live: tuple[App, str], browser: Browser, provider: FakeProvider
) -> None:
    app, base_url = live
    provider.route("PING", [text_turn("ok")] * 3)
    page = await signed_in(browser, base_url)
    await _open_crew(app, page)
    box, hint = page.locator("#input"), page.locator("#sp-wakes")
    await expect(hint).to_have_text("This will wake beta (the leader).")
    await box.press_sequentially("PING @al")
    await box.press("Enter")
    await expect(hint).to_have_text("This will wake alpha.")
    await box.press_sequentially("@everyone")
    await expect(hint).to_have_text(
        "This will wake beta (the leader), alpha, and gamma ray."
    )
    await box.fill("PING @bob")
    await expect(hint).to_contain_text("@bob is not in this squad")

    await box.fill("PING @alpha")
    await page.locator("#sendbtn").click()
    await expect(box).to_have_value("")
    await expect(hint).to_have_text("This will wake beta (the leader).")


async def test_names_in_posts_stand_out_and_the_rest_is_plain_text(
    live: tuple[App, str], browser: Browser, provider: FakeProvider
) -> None:
    app, base_url = live
    provider.route("PING", [text_turn("ok")] * 3)
    page = await signed_in(browser, base_url)
    await _open_crew(app, page)
    text = "PING @gamma ray **see @alpha** `@beta` me@beta <b>@everyone</b>"
    await page.locator("#input").fill(text)
    await page.locator("#sendbtn").click()
    post = page.locator("#sp-posts li")
    await expect(post).to_contain_text("<b>@everyone</b>")
    await expect(post.locator(".mention")).to_have_text(
        ["@gamma ray", "@alpha", "@everyone"]
    )


async def test_the_owners_posts_say_you_and_a_sessions_say_its_name(
    live: tuple[App, str], browser: Browser, provider: FakeProvider
) -> None:
    app, base_url = live
    # Made before chief kept these names for itself: its posts are not the owner's.
    await _seed(app, "web:the owner", ALPHA, BETA)
    await _crew(app)
    [crew] = await _squads(app).all()
    await _squads(app).add_member(crew.id, "web:the owner", made=False)
    said = [tool_turn("group_chat", {"text": "here"}), text_turn("done")]
    provider.route("PING", said * 2)
    provider.route("Your role:", [text_turn("ok")] * 6)
    page = await signed_in(browser, base_url)
    await _open_page(page)
    writers = page.locator("#sp-posts .meta")

    await page.locator("#input").fill("hello all")
    await page.locator("#sendbtn").click()
    await expect(writers).to_have_text(["You, just now"])
    for count, thread in enumerate((ALPHA, "web:the owner"), start=2):
        await app.dispatcher.handle(Message("web", SYSTEM, thread, "PING"))
        await expect(writers).to_have_count(count)
    await expect(writers).to_have_text(
        ["You, just now", "alpha, just now", "the owner, just now"]
    )


async def test_a_woken_session_shows_as_working_on_an_answer_until_it_posts(
    live: tuple[App, str], browser: Browser, provider: FakeProvider
) -> None:
    """The mark is on the message that woke it, and its answer shows with no reload."""
    app, base_url = live
    provider.gate = asyncio.Event()
    answer = tool_turn("group_chat", {"text": "here, on it"})
    provider.route("PING", [answer, text_turn("done")])
    page = await signed_in(browser, base_url)
    await _open_crew(app, page)
    await page.locator("#input").fill("@alpha PING are you there?")
    await page.locator("#sendbtn").click()

    asked = page.locator("#sp-posts li", has_text="PING")
    await expect(asked.locator(".answering")).to_have_text(
        "alpha is working on an answer"
    )
    await _reload(page)
    await expect(asked.locator(".answering")).to_have_text(
        "alpha is working on an answer"
    )
    await let_through(provider, 1)
    await expect(page.locator("#sp-posts li")).to_have_count(2)
    said = page.locator("#sp-posts li").nth(1)
    await expect(said).to_contain_text("here, on it")
    await expect(said.locator(".meta")).to_have_text("alpha, just now")
    await expect(asked.locator(".answering")).to_be_empty()

    await at_call(provider, 2)  # it has posted, and its turn goes on
    await _reload(page)
    marks = page.locator("#sp-posts li .answering")
    await expect(marks).to_have_text(["", ""])
    await let_through(provider, 2)


async def test_a_session_at_work_is_marked_once_it_has_read_the_message(
    live: tuple[App, str], browser: Browser, provider: FakeProvider
) -> None:
    app, base_url = live
    provider.gate = asyncio.Event()
    look = tool_turn("squad", {"action": "members"})
    provider.route("BUSY", [look, text_turn("no need to answer"), text_turn("ok")])
    page = await signed_in(browser, base_url)
    await _open_crew(app, page)
    turn = asyncio.create_task(
        app.dispatcher.handle(Message("web", SYSTEM, ALPHA, "BUSY"))
    )
    await at_call(provider, 1)
    await page.locator("#input").fill("@alpha are you there?")
    await page.locator("#sendbtn").click()
    mark = page.locator("#sp-posts li .answering")
    await expect(mark).to_have_count(1)
    await _shows_working(page, ALPHA)
    await expect(mark).to_be_empty()

    await let_through(provider, 1)
    await expect(mark).to_have_text("alpha is working on an answer")
    provider.gate.set()
    await turn
    await expect(mark).to_be_empty()


async def _expect_quiet_line(page: Page, line: str, text: str) -> None:
    """The chat has one group row: ``line``, which opens to ``text`` and closes."""
    row = page.locator("#log .msg.group")
    await expect(row).to_have_count(1)
    summary, body = row.locator("summary"), row.locator(".group-text")
    await expect(summary).to_have_text(line)
    await expect(body).to_be_hidden()
    await summary.click()
    await expect(body).to_be_visible()
    await expect(body).to_contain_text(text)
    await expect(body).not_to_contain_text("<")
    await summary.click()
    await expect(body).to_be_hidden()
    await expect(page.locator("#log")).not_to_contain_text("You:")


async def test_a_quiet_line_names_chief_or_the_whole_session(
    live: tuple[App, str], browser: Browser, provider: FakeProvider
) -> None:
    """chief's notice reads as a notice; a session keeps its whole name."""
    app, base_url = live
    page = await signed_in(browser, base_url)
    await _open_crew(app, page)
    await page.locator('#buflist li[data-thread="web:beta"] .open').click()
    # Its history is in: the first paint would wipe rows added here before it. "live"
    # may still be the last chat's.
    await expect(page.locator("#log .empty")).to_be_visible()

    await page.evaluate(
        """() => {
            addOwner({text: "stopped", mail: "chief", notice: true});
            addOwner({text: "hi", mail: "web:Paris, France"});
        }"""
    )
    await expect(page.locator("#log .msg.group summary")).to_have_text(
        ["Notice from chief", "Message from Paris, France"]
    )


async def test_a_direct_message_is_a_quiet_line_in_the_receivers_chat(
    live: tuple[App, str], browser: Browser, provider: FakeProvider
) -> None:
    """A session's message shows as its quiet line, live and after a reload."""
    app, base_url = live
    provider.route("DM-PING", [text_turn("heard you")])
    page = await signed_in(browser, base_url)
    await _open_crew(app, page)
    await page.locator('#buflist li[data-thread="web:beta"] .open').click()
    await expect(page.locator("#conn")).to_have_class("live")

    line, text = "Message from alpha", "DM-PING are you there?"
    assert app.peers is not None
    await app.peers.router.send(ALPHA, Recipients((BETA,)), text)
    await expect(page.locator("#log .msg.chief")).to_have_text("Chief: heard you")
    await _expect_quiet_line(page, line, text)

    await page.reload()
    await page.locator('#buflist li[data-thread="web:beta"] .open').click()
    await expect(page.locator("#log .msg.chief")).to_have_text("Chief: heard you")
    await _expect_quiet_line(page, line, text)


async def test_a_group_message_is_a_quiet_line_in_the_sessions_own_chat(
    live: tuple[App, str], browser: Browser, provider: FakeProvider
) -> None:
    """The same as it arrives, once its turn has ended and after a reload."""
    app, base_url = live
    provider.gate = asyncio.Event()
    answer = tool_turn("group_chat", {"text": "here"})
    provider.route("PING", [answer, text_turn("told them")])
    page = await signed_in(browser, base_url)
    await _open_crew(app, page)
    await page.locator('#buflist li[data-thread="web:beta"] .open').click()
    await expect(page.locator("#conn")).to_have_class("live")
    await expect(page.locator("#log .empty")).to_be_visible()

    line, text = "Message from the group chat", "PING are you there?"
    await on_web(app, f"/squad post crew {text}", "web:main")
    await at_call(provider, 1)
    await _expect_quiet_line(page, line, text)
    shown = await page.locator("#log .msg.group").inner_html()

    provider.gate.set()
    await expect(page.locator("#log .msg.chief")).to_have_text("Chief: told them")
    await expect(page.locator("#working")).to_be_hidden()
    await _expect_quiet_line(page, line, text)

    await page.reload()
    await page.locator('#buflist li[data-thread="web:beta"] .open').click()
    await expect(page.locator("#log .msg.chief")).to_have_text("Chief: told them")
    await _expect_quiet_line(page, line, text)
    assert await page.locator("#log .msg.group").inner_html() == shown


async def test_messages_that_woke_others_are_one_quiet_line_of_earlier_ones(
    live: tuple[App, str], browser: Browser, provider: FakeProvider
) -> None:
    app, base_url = live
    provider.route("CATCH-UP", [text_turn("caught up")])
    provider.route("PING", [text_turn("ok")] * 3)
    page = await signed_in(browser, base_url)
    await _open_crew(app, page)
    await page.locator('#buflist li[data-thread="web:beta"] .open').click()
    await expect(page.locator("#log .empty")).to_be_visible()
    for text in ("one", "two"):
        await on_web(app, f"/squad post crew @alpha PING {text}", "web:main")
    await app.dispatcher.handle(owner("web", BETA, "CATCH-UP"))

    async def shows_both() -> None:
        said = page.locator("#log .msg.owner")
        await expect(said).to_have_text(["You: CATCH-UP"])
        row = page.locator("#log .msg.group")
        await expect(row.locator("summary")).to_have_text("Earlier group chat messages")
        await row.locator("summary").click()
        for text in ("PING one", "PING two"):
            await expect(row.locator(".group-text")).to_contain_text(text)

    await expect(page.locator("#log .msg.chief")).to_have_text("Chief: caught up")
    await shows_both()
    await page.reload()
    await page.locator('#buflist li[data-thread="web:beta"] .open').click()
    await shows_both()


async def test_a_turn_that_ends_with_no_post_is_not_marked_as_answering_later(
    live: tuple[App, str], browser: Browser, provider: FakeProvider
) -> None:
    app, base_url = live
    first, later = asyncio.Event(), asyncio.Event()
    thanks = tool_turn("group_chat", {"text": "@alpha PING all done, thanks"})
    # It is told of each stop of alpha's too.
    provider.route("NUDGE", [thanks, *[text_turn("told it")] * 5])
    provider.route("LATER", [text_turn("ok")], hold=later)
    provider.route("PING", [text_turn("no need to answer")], hold=first)
    page = await signed_in(browser, base_url)
    await _open_crew(app, page)
    await app.dispatcher.handle(Message("web", SYSTEM, BETA, "NUDGE"))
    mark = page.locator("#sp-posts li .answering")
    await expect(mark).to_have_text("alpha is working on an answer")
    first.set()
    await expect(mark).to_be_empty()
    await _reload(page)

    # Returns once the turn it starts ends, so it runs beside the checks.
    turn = asyncio.create_task(
        app.dispatcher.handle(Message("web", SYSTEM, ALPHA, "LATER"))
    )
    await _shows_working(page, ALPHA)
    await expect(mark).to_be_empty()
    later.set()
    await turn
