"""Browser e2e for the squad page's layout (#555): what waits on the owner above the
group chat, and the rest in the side panel. Chromium against a real daemon; only the
LLM is
stubbed. Opt-in: marked ``browser`` like the other squad tests.
"""

import asyncio
import os
from pathlib import Path
from typing import Literal

import pytest
from playwright.async_api import Browser, Page, Route, expect

from chief.adapters.base import SYSTEM, Message
from chief.boot.app import App
from chief.persistence.models import SpendRow
from chief.persistence.session_files import SESSION_INSTRUCTIONS_MAX_CHARS
from chief.persistence.tasks import SquadTask
from chief.squads.instructions import squad_instructions_file
from tests.boot.test_e2e_squads import (
    _crew,
    _open_squad,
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

__all__ = ["browser", "live", "provider"]  # fixtures

SAID = (
    (None, "Morning all. The release goes out on Friday: what is left?"),
    ("web:beta", "Two things: the **changelog** and one failing check on #1."),
    ("web:alpha", "I have the changelog. Draft is in `notes/changelog.md`."),
    (None, "@alpha thanks. Keep it short, and link #2."),
    ("web:alpha", "Done. Ready for a look whenever you like."),
)
DIRECT_TALK = [
    {"role": "user", "content": "How is the release going?"},
    {"role": "assistant", "content": "On track. The changelog is the last piece."},
]

pytestmark = [
    pytest.mark.browser,
    pytest.mark.timeout(120),
    pytest.mark.asyncio(loop_scope="module"),  # the loop its Chromium runs on
]

# Elements of the squad's view drawn past the right edge of the window. Tabs scroll
# along their own row by design, so their contents are left out.
SPILLING = """() => [...document.querySelectorAll(
    '#squadpage *, #sp-waiting *, #chat-panel:not([hidden]) *')].filter((e) => {
  return e.getClientRects().length && !e.closest('.sp-tabs')
    && e.getBoundingClientRect().right > innerWidth + 1;
}).map((e) => e.id || e.className || e.tagName)"""


async def _card_on_beta(
    app: App,
    provider: FakeProvider,
    browser: Browser,
    base_url: str,
    width: int = 1280,
    path: str = "probe.txt",
) -> Page:
    """Sign in with beta's chat holding a write that waits on the owner."""
    await _seed(app, "web:alpha", "web:beta")
    await _crew(app)
    provider.route(
        "LEAD-WRITE",
        [
            tool_turn("write_file", {"path": path, "content": "hi"}),
            text_turn("ok"),
            text_turn("done"),  # an answered card gets a turn of its own
        ],
    )
    page = await signed_in(browser, base_url, width=width)
    if width < 500:
        await page.locator("#menu").click()
    await _row(page, "beta").locator(".open").click()
    await page.fill("#input", "LEAD-WRITE")
    await page.press("#input", "Enter")
    await expect(page.locator(".approval")).to_be_visible()
    return page


async def _open_crew(page: Page) -> None:
    """Open crew's group chat, leaving the panel as it was."""
    await _squad(page, "crew").locator(".squad-name").click()


async def _crew_with_tasks(app: App) -> None:
    """The crew, with one To do task and one Done task."""
    await _seed(app, "web:alpha", "web:beta")
    await _crew(app)
    [crew] = await _squads(app).all()
    await _squads(app).tasks.save(
        crew.id,
        [SquadTask(1, "Draft", status="todo"), SquadTask(2, "Ship", status="done")],
    )


async def test_what_waits_on_the_owner_shows_with_the_panel_shut(
    live: tuple[App, str], browser: Browser, provider: FakeProvider
) -> None:
    app, base_url = live
    page = await _card_on_beta(app, provider, browser, base_url)
    await _open_crew(page)

    await expect(page.locator("#chat-panel")).to_be_hidden()
    strip = page.get_by_role("region", name="Waiting on you")
    await expect(strip.locator(".approval")).to_be_visible()
    await expect(strip.get_by_role("button", name="Open beta")).to_be_visible()
    above, below = [
        await part.bounding_box() for part in (strip, page.locator("#squadpage"))
    ]
    assert above and below
    assert above["y"] + above["height"] <= below["y"]


async def test_the_icon_opens_the_squads_panel_and_it_holds_the_rest(
    live: tuple[App, str], browser: Browser
) -> None:
    app, base_url = live
    await _seed(app, "web:alpha", "web:beta")
    await _crew(app)
    page = await signed_in(browser, base_url)
    await _open_crew(page)

    icon = page.get_by_role("button", name="Settings for Squad crew")
    await expect(icon).to_have_attribute("aria-expanded", "false")
    await icon.click()

    panel = page.get_by_role("complementary", name="Settings for Squad crew")
    await expect(panel.get_by_role("tab")).to_have_text(
        ["Tasks", "Members", "Direct messages", "Settings"]
    )
    await expect(panel.get_by_role("button", name="New task")).to_be_visible()
    await expect(panel.get_by_role("button", name="Rename")).to_be_hidden()
    await expect(page.locator("#cp-main")).to_be_hidden()
    assert await page.locator("#squadpage :is(form, [role=tab])").count() == 0

    # Back to a member's chat, the panel stays and is that chat's.
    await _row(page, "alpha").locator(".open").click()
    await expect(page.locator("#cp-title")).to_have_text("alpha")
    await expect(page.locator("#cp-squad")).to_be_hidden()
    await expect(page.locator("#cp-main")).to_be_visible()


async def test_a_card_waiting_on_the_owner_is_answered_from_the_page(
    live: tuple[App, str], browser: Browser, provider: FakeProvider, tmp_path: Path
) -> None:
    app, base_url = live
    page = await _card_on_beta(
        app, provider, browser, base_url, path=str(tmp_path / "probe.txt")
    )
    await _open_crew(page)

    await (
        page.locator("#sp-cards")
        .get_by_role("button", name="Allow", exact=True)
        .click()
    )

    await expect(page.locator("#sp-cards .approval")).to_have_count(0)
    await expect(page.locator("#sp-waiting")).to_be_hidden()


async def test_a_card_answered_in_its_chat_leaves_the_page_live(
    live: tuple[App, str], browser: Browser, provider: FakeProvider, tmp_path: Path
) -> None:
    app, base_url = live
    page = await _card_on_beta(
        app, provider, browser, base_url, path=str(tmp_path / "probe.txt")
    )
    await _open_crew(page)
    await expect(page.locator("#sp-cards .approval")).to_have_count(1)

    other = await signed_in(browser, base_url)
    await _row(other, "beta").locator(".open").click()
    await (
        other.locator(".approval")
        .get_by_role("button", name="Allow", exact=True)
        .click()
    )

    await expect(page.locator("#sp-cards .approval")).to_have_count(0)
    await expect(page.locator("#sp-waiting")).to_be_hidden()


async def test_at_900px_the_chat_list_is_a_drawer_while_the_panel_is_open(
    live: tuple[App, str], browser: Browser
) -> None:
    app, base_url = live
    await _seed(app, "web:alpha", "web:beta")
    await _crew(app)
    page = await signed_in(browser, base_url, width=900)
    await _open_crew(page)
    await expect(page.locator("#buffers")).to_be_visible()

    await page.locator("#policy-btn").click()

    await expect(page.locator("#buffers")).to_be_hidden()
    await expect(page.locator("#menu")).to_be_visible()
    await expect(page.locator("#squadpage")).not_to_have_attribute("inert", "")
    assert await page.evaluate("document.documentElement.scrollWidth <= innerWidth")


async def test_a_squad_at_its_limit_says_so_with_the_way_to_raise_it(
    live: tuple[App, str], browser: Browser
) -> None:
    app, base_url = live
    await _seed(app, "web:alpha", "web:beta")
    await _crew(app)
    [crew] = await _squads(app).all()
    await _squads(app).set_limit(crew.id, 0.0)
    await _squads(app).set_stopped(crew.id, True)
    page = await signed_in(browser, base_url, width=390)
    await page.locator("#menu").click()
    await _open_crew(page)

    stopped = page.locator("#sp-stopped")
    await expect(stopped).to_contain_text("Stopped at its $0.00 limit.")
    if shots := os.environ.get("CHIEF_E2E_SHOTS"):
        await page.wait_for_timeout(1000)
        await page.screenshot(path=f"{shots}/waiting-stopped-390.png")
    await stopped.get_by_role("button", name="Change the limit").click()

    await expect(page.locator("#sp-limit")).to_be_focused()
    await expect(page.locator("#chat-panel")).to_be_visible()


async def test_with_nothing_waiting_there_is_no_strip_and_no_task_column(
    live: tuple[App, str], browser: Browser
) -> None:
    app, base_url = live
    await _seed(app, "web:alpha", "web:beta")
    await _crew(app)
    page = await signed_in(browser, base_url)
    await _open_squad(page)

    await expect(page.locator("#sp-waiting")).to_be_hidden()
    await expect(page.get_by_role("heading", name="Waiting on you")).to_be_hidden()
    await expect(page.locator("#sp-none")).to_be_visible()
    await expect(page.locator("#sp-columns")).to_be_empty()
    await expect(page.get_by_role("button", name="New task")).to_be_visible()


async def test_the_header_names_the_leader_and_spend_with_stop_at_the_right(
    live: tuple[App, str], browser: Browser
) -> None:
    app, base_url = live
    await _seed(app, "web:alpha", "web:beta")
    await _crew(app)
    page = await signed_in(browser, base_url)
    await _open_crew(page)

    await expect(page.locator("#model")).to_have_text("Led by beta · Spent $0.00")
    stop, theme = page.locator("#topbar #sp-stop"), page.locator("#theme")
    await expect(stop).to_be_visible()
    stop_box, theme_box = await stop.bounding_box(), await theme.bounding_box()
    assert stop_box and theme_box
    assert stop_box["x"] > theme_box["x"]


async def test_a_chat_with_others_spend_is_on_its_own_line_outside_the_limit(
    live: tuple[App, str], browser: Browser
) -> None:
    app, base_url = live
    await _seed(app, "web:alpha", "web:beta")
    await _crew(app)
    squad = next(s for s in await _squads(app).all() if s.name == "crew")
    async with app.store._factory() as db:
        db.add(SpendRow(thread_key="web:alpha", cost=0.4, squad=squad.outside_key))
        await db.commit()
    page = await signed_in(browser, base_url)
    await _open_squad(page)

    await expect(page.locator("#sp-outside-spend")).to_have_text(
        "Chats with others, outside the limit: $0.40"
    )
    await expect(page.locator("#model")).to_have_text("Led by beta · Spent $0.00")


async def test_mail_waiting_on_a_leader_is_named_on_its_squad_page(
    live: tuple[App, str], browser: Browser
) -> None:
    app, base_url = live
    await _seed(app, "web:alpha", "web:beta")
    await _crew(app)
    page = await signed_in(browser, base_url)

    async def waiting_from_alpha(route: Route) -> None:
        # The server names whose mail waits for the leader; the page only paints it.
        view = await (await route.fetch()).json()
        await route.fulfill(json={**view, "mail_waiting": ["alpha"]})

    await page.route("**/squads/page*", waiting_from_alpha)
    await _open_crew(page)

    await expect(page.locator("#sp-mail-waiting")).to_have_text(
        "Mail waiting from alpha, read once the hourly wake limit lifts"
    )


async def test_a_squad_without_a_chat_with_others_shows_no_outside_line(
    live: tuple[App, str], browser: Browser
) -> None:
    app, base_url = live
    await _seed(app, "web:alpha", "web:beta")
    await _crew(app)
    page = await signed_in(browser, base_url)
    await _open_crew(page)

    await expect(page.locator("#model")).to_have_text("Led by beta · Spent $0.00")
    await expect(page.locator("#sp-outside-spend")).to_be_hidden()


async def test_the_squad_tabs_switch_by_keyboard_and_keep_the_open_one(
    live: tuple[App, str], browser: Browser
) -> None:
    app, base_url = live
    await _seed(app, "web:alpha", "web:beta")
    await _crew(app)
    page = await signed_in(browser, base_url)
    await _open_squad(page)

    tasks = page.get_by_role("tab", name="Tasks")
    members = page.get_by_role("tab", name="Members")
    await expect(tasks).to_have_attribute("aria-selected", "true")
    await expect(page.locator("#sp-panel-tasks")).to_be_visible()
    await tasks.focus()
    await page.keyboard.press("ArrowRight")
    await expect(members).to_have_attribute("aria-selected", "true")
    await expect(members).to_be_focused()
    await expect(page.locator("#sp-panel-members")).to_be_visible()
    await expect(page.locator("#sp-panel-tasks")).to_be_hidden()

    await page.get_by_role("tab", name="Settings").click()
    await page.locator("#sp-repo").fill("/tmp/typed-draft")
    await page.evaluate("() => refreshPage()")
    await expect(page.get_by_role("tab", name="Settings")).to_have_attribute(
        "aria-selected", "true"
    )
    await expect(page.locator("#sp-repo")).to_have_value("/tmp/typed-draft")


async def test_the_open_tab_stays_when_switching_to_another_squad(
    live: tuple[App, str], browser: Browser
) -> None:
    app, base_url = live
    await _seed(app, "web:alpha", "web:beta", "web:gamma")
    await _crew(app)
    await _squads(app).insert("hq", "web:gamma", made=False, member=None)
    page = await signed_in(browser, base_url)
    await _open_squad(page)
    await page.get_by_role("tab", name="Settings").click()

    await _squad(page, "hq").locator(".squad-name").click()

    await expect(page.get_by_role("tab", name="Settings")).to_have_attribute(
        "aria-selected", "true"
    )
    await expect(page.locator("#sp-panel-settings")).to_be_visible()
    await expect(page.locator("#cp-title")).to_have_text("Squad hq")


async def test_nothing_on_the_page_runs_past_the_edge_at_320px(
    live: tuple[App, str], browser: Browser, provider: FakeProvider, tmp_path: Path
) -> None:
    """A member's card, with a long member name and path, at phone width: its four
    buttons are all there, and nothing runs past the edge."""
    app, base_url = live
    member = "a-member-with-a-very-long-name-for-the-phone"
    long_path = tmp_path.joinpath(*["a-folder-with-a-very-long-name"] * 4, "probe.txt")
    await _seed(app, "web:beta", f"web:{member}")
    await _crew(app, member=(f"web:{member}", False))
    provider.route("Your role: leader", [text_turn("noted")] * 5)
    provider.route(
        "MEMBER-WRITE",
        [
            tool_turn("write_file", {"path": str(long_path), "content": "hi"}),
            text_turn("ok"),
        ],
    )
    page = await signed_in(browser, base_url, width=320)
    await page.locator("#menu").click()
    await _open_crew(page)
    await page.locator("#input").fill(f"@{member} MEMBER-WRITE")
    await page.locator("#sendbtn").click()
    card = page.locator("#sp-cards .approval")
    await expect(card).to_contain_text("probe.txt")
    await expect(card.locator("button")).to_have_text(
        [
            "Allow",
            f"Always in member {member}",
            "Always everywhere",
            "Don\u2019t allow",
        ]
    )

    assert await page.evaluate("document.documentElement.scrollWidth <= innerWidth")
    assert await page.evaluate(SPILLING) == []

    await page.locator("#policy-btn").click()
    for tab in ("Tasks", "Members", "Direct messages", "Settings"):
        await page.get_by_role("tab", name=tab).click()
        assert await page.evaluate(SPILLING) == [], tab


async def test_a_second_card_arriving_live_keeps_a_note_being_typed(
    live: tuple[App, str], browser: Browser, provider: FakeProvider, tmp_path: Path
) -> None:
    app, base_url = live
    page = await _card_on_beta(
        app, provider, browser, base_url, path=str(tmp_path / "first.txt")
    )
    await _open_crew(page)
    note = page.locator("#sp-cards .approval").first.locator(".reason")
    await note.fill("half a thought")
    await note.focus()
    provider.route(
        "PING-SECOND",
        [
            tool_turn(
                "write_file", {"path": str(tmp_path / "second.txt"), "content": "hi"}
            ),
            text_turn("asked"),
            text_turn("done"),
        ],
    )
    provider.route("Your role:", [text_turn("ok")] * 10)

    # A second card needs a second turn; a leader's chat queues it behind the first.
    await app.dispatcher.handle(Message("web", SYSTEM, "web:alpha", "PING-SECOND"))

    await expect(page.locator("#sp-cards .approval")).to_have_count(2)
    await expect(note).to_have_value("half a thought")
    await expect(note).to_be_focused()


async def test_a_card_already_answered_leaves_the_page_with_no_open_link(
    live: tuple[App, str], browser: Browser, provider: FakeProvider, tmp_path: Path
) -> None:
    app, base_url = live
    page = await _card_on_beta(
        app, provider, browser, base_url, path=str(tmp_path / "probe.txt")
    )
    await _open_crew(page)

    async def answered_before(route: Route) -> None:
        await route.fetch()  # the card settles on the server...
        await route.fulfill(status=409, body="no pending card")  # ...then refuses

    await page.route("**/approve", answered_before)
    await (
        page.locator("#sp-cards")
        .get_by_role("button", name="Allow", exact=True)
        .click()
    )

    await expect(page.locator("#sp-cards")).to_be_hidden()
    await expect(page.locator("#sp-cards").get_by_role("button")).to_have_count(0)


async def test_only_the_task_columns_that_hold_a_task_show_one_under_another(
    live: tuple[App, str], browser: Browser
) -> None:
    app, base_url = live
    await _crew_with_tasks(app)
    page = await signed_in(browser, base_url)
    await _open_squad(page)

    await expect(page.locator("#sp-columns .col h4")).to_have_text(
        ["To do", "Done (1)"]
    )
    lefts = await page.locator("#sp-columns .col").evaluate_all(
        "(cols) => cols.map((c) => c.getBoundingClientRect().left)"
    )
    assert lefts[0] == lefts[1]
    button = await page.locator("#sp-newtask").bounding_box()
    columns = await page.locator("#sp-columns").bounding_box()
    assert button and columns
    assert columns["y"] - (button["y"] + button["height"]) >= 8


async def test_the_phone_shows_no_empty_task_column(
    live: tuple[App, str], browser: Browser
) -> None:
    app, base_url = live
    await _crew_with_tasks(app)
    page = await signed_in(browser, base_url, width=390)
    await page.locator("#menu").click()
    await _open_squad(page)

    await expect(page.locator("#sp-columns .col h4")).to_have_text(
        ["To do", "Done (1)"]
    )
    assert await page.evaluate("document.documentElement.scrollWidth <= innerWidth")
    assert await page.evaluate(SPILLING) == []


CARD_GEOMETRY = """() => {
  const box = document.getElementById('sp-cards').getBoundingClientRect().width;
  return [...document.querySelectorAll('#sp-cards li')].map((li) => {
    const card = li.querySelector('.approval').getBoundingClientRect();
    const link = [...li.querySelectorAll('button')]
      .find((b) => b.textContent.startsWith('Open')).getBoundingClientRect();
    return {box, width: card.width, cardBottom: card.bottom, linkTop: link.top};
  });
}"""


@pytest.mark.parametrize("width", [1280, 390, 320])
async def test_each_waiting_card_fills_the_box_with_its_link_below(
    live: tuple[App, str],
    browser: Browser,
    provider: FakeProvider,
    tmp_path: Path,
    width: int,
) -> None:
    app, base_url = live
    long_path = str(tmp_path / ("long-" + "x" * 120 + ".txt"))
    page = await _card_on_beta(
        app, provider, browser, base_url, width=width, path=long_path
    )
    if width < 500:
        await page.locator("#menu").click()
    await _open_crew(page)
    provider.route(
        "PING-SECOND",
        [
            tool_turn("write_file", {"path": "s.txt", "content": "hi"}),
            text_turn("asked"),
            text_turn("done"),
        ],
    )
    provider.route("Your role:", [text_turn("ok")] * 10)

    # A second card needs a second turn; a leader's chat queues it behind the first.
    await app.dispatcher.handle(Message("web", SYSTEM, "web:alpha", "PING-SECOND"))

    await expect(page.locator("#sp-cards .approval")).to_have_count(2)
    rows = await page.evaluate(CARD_GEOMETRY)
    assert len(rows) == 2
    if shots := os.environ.get("CHIEF_E2E_SHOTS"):
        await page.wait_for_timeout(1000)
        await page.screenshot(path=f"{shots}/waiting-cards-{width}.png")
    for row in rows:
        assert row["width"] == pytest.approx(row["box"], abs=1)
        assert row["linkTop"] >= row["cardBottom"]


# The chevron's matrix: its x-scale is cos(45deg) closed and cos(225deg) open, so
# a negative value means it has turned.
CHEVRON_A = """new DOMMatrix(getComputedStyle(
  document.querySelector('#sp-columns details.col[data-status="done"] summary'),
  '::after').transform).a"""


async def test_done_is_folded_shut_and_stays_open_across_a_refresh(
    live: tuple[App, str], browser: Browser
) -> None:
    app, base_url = live
    await _crew_with_tasks(app)
    page = await signed_in(browser, base_url)
    await _open_squad(page)
    done = page.locator('#sp-columns details.col[data-status="done"]')
    await expect(done.locator(".task")).to_be_hidden()
    assert not await done.evaluate("(col) => col.open")
    assert await page.evaluate(f"() => {CHEVRON_A}") > 0

    await done.locator("summary").click()
    await expect(done.locator(".task")).to_be_visible()
    await page.wait_for_function(f"() => {CHEVRON_A} < 0")
    await page.evaluate(
        "() => postJSON('/squads/tasks', {squad: 'crew', name: 'Third', "
        "description: '', note: '', depends_on: [], assignees: []})"
    )
    await page.evaluate("() => refreshPage()")

    await expect(page.locator("#sp-columns")).to_contain_text("Third")
    assert await done.evaluate("(col) => col.open")


@pytest.mark.parametrize("width", [1280, 390])
async def test_the_tab_row_scrolls_sideways_but_not_down(
    live: tuple[App, str], browser: Browser, width: int
) -> None:
    app, base_url = live
    await _seed(app, "web:alpha", "web:beta")
    await _crew(app)
    page = await signed_in(browser, base_url, width=width)
    if width < 500:
        await page.locator("#menu").click()
    await _open_squad(page)

    overflow = await page.locator("#sp-tabs").evaluate(
        "(tabs) => ({tall: tabs.scrollHeight - tabs.clientHeight,"
        " wide: tabs.scrollWidth - tabs.clientWidth})"
    )
    assert overflow["tall"] <= 0
    if width < 500:
        assert overflow["wide"] > 0


@pytest.mark.parametrize("talk", [True, False])
@pytest.mark.parametrize("theme", ["light", "dark"])
@pytest.mark.parametrize("width", [1280, 900, 390])
async def test_the_squad_page_at_each_width_and_theme(
    live: tuple[App, str],
    browser: Browser,
    provider: FakeProvider,
    width: int,
    theme: Literal["light", "dark"],
    talk: bool,
) -> None:
    """Keeps the page's screenshots for review when CHIEF_E2E_SHOTS is set."""
    app, base_url = live
    await _crew_with_tasks(app)
    [crew] = await _squads(app).all()
    if talk:
        await _squads(app).add_member(crew.id, "web:gamma", made=False)
        await _posts(app, *SAID)
    else:
        await _squads(app).set_members_talk(crew.id, False)
        await app.store.append("web:beta", DIRECT_TALK)
    provider.route("Your role:", [text_turn("ok")] * 10)
    page = await signed_in(browser, base_url, width=width)
    await page.emulate_media(color_scheme=theme)  # theme.js reads it on load
    await page.reload()
    if width < 760:
        await page.locator("#menu").click()
    await _open_crew(page)
    if width < 760:
        await expect(page.locator("#buffers")).to_be_hidden()  # slide-out ends
    if talk:
        await expect(page.locator("#sp-posts li")).to_have_count(len(SAID))
    else:
        await expect(page.locator("#log .msg.chief")).to_be_visible()

    shots = os.environ.get("CHIEF_E2E_SHOTS")
    name = f"{width}-{theme}-{'group' if talk else 'leader'}"
    await expect(page.locator("#conn-label")).to_have_text("Connected")
    assert await page.evaluate("document.documentElement.scrollWidth <= innerWidth")
    if shots:
        await page.wait_for_timeout(1000)  # the rows' fills finish moving
        await page.screenshot(path=f"{shots}/{name}.png")

    await page.locator("#policy-btn").click()
    await expect(page.locator("#sp-columns .col h4").first).to_be_visible()
    assert await page.evaluate("document.documentElement.scrollWidth <= innerWidth")
    assert await page.evaluate(SPILLING) == []
    if 760 <= width < 1100:
        await expect(page.locator("#buffers")).to_be_hidden()  # slide-out ends
    if shots:
        await page.wait_for_timeout(1000)
        await page.screenshot(path=f"{shots}/{name}-panel.png")
        await page.get_by_role("tab", name="Settings").click()
        await page.screenshot(path=f"{shots}/{name}-settings.png")


async def test_settings_save_the_instructions_and_a_refusal_keeps_the_typed_text(
    live: tuple[App, str], browser: Browser
) -> None:
    app, base_url = live
    await _crew_with_tasks(app)
    page = await signed_in(browser, base_url)
    await _open_squad(page)
    await page.get_by_role("tab", name="Settings").click()
    box = page.locator("#sp-instructions")
    save = page.locator("#sp-instructions-form button")

    async def save_and_repaint() -> None:
        async with page.expect_response("**/squads/instructions"):
            async with page.expect_response(lambda r: "/squads/page" in r.url):
                await save.click()

    await box.fill("Ship on Fridays.")
    await save_and_repaint()
    await expect(box).to_have_value("Ship on Fridays.")
    [crew] = await _squads(app).all()
    assert squad_instructions_file(crew.key).read_text() == "Ship on Fridays.\n"

    # Saving again with nothing typed must keep the saved text, not a stale default.
    await save_and_repaint()
    assert squad_instructions_file(crew.key).read_text() == "Ship on Fridays.\n"

    too_long = "x" * (SESSION_INSTRUCTIONS_MAX_CHARS + 1)
    await box.fill(too_long)
    await save.click()
    await expect(page.locator("#toast")).to_contain_text(
        str(SESSION_INSTRUCTIONS_MAX_CHARS)
    )
    await expect(box).to_have_value(too_long)


async def test_settings_say_when_others_could_learn_the_instructions(
    live: tuple[App, str], browser: Browser
) -> None:
    app, base_url = live
    await _crew_with_tasks(app)
    page = await signed_in(browser, base_url)
    await _open_squad(page)
    await page.get_by_role("tab", name="Settings").click()
    warning = page.locator("#sp-instructions-outside")
    await expect(page.locator("#sp-instructions")).to_be_visible()
    await expect(warning).to_be_hidden()

    [crew] = await _squads(app).all()
    await app.store.ensure_session("+15559990000", "imessage")
    await _squads(app).set_members_talk(crew.id, False)
    await _squads(app).add_member(crew.id, "+15559990000", False)
    await expect(warning).to_contain_text("could be talked into repeating")


async def test_a_save_is_refused_when_the_file_changed_while_the_owner_typed(
    live: tuple[App, str], browser: Browser
) -> None:
    app, base_url = live
    await _crew_with_tasks(app)
    [crew] = await _squads(app).all()
    path = squad_instructions_file(crew.key)
    path.parent.mkdir(parents=True)
    # Windows line ends, which a textarea's value would not give back.
    path.write_bytes(b"First.\r\nSecond.\r\n")
    page = await signed_in(browser, base_url)
    await _open_squad(page)
    await page.get_by_role("tab", name="Settings").click()
    box = page.locator("#sp-instructions")
    await expect(box).to_have_value("First.\nSecond.")

    await box.fill("Mine.")
    path.write_text("Theirs.\n")
    await page.evaluate("refreshPage()")  # a live refresh must not hide the change
    await page.locator("#sp-instructions-form button").click()

    await expect(page.locator("#toast")).to_contain_text("changed since")
    await expect(box).to_have_value("Mine.")
    assert path.read_text() == "Theirs.\n"

    # Back to the text it was loaded with, the box holds no draft: it follows the file.
    await box.fill("First.\nSecond.")
    await page.evaluate("refreshPage()")
    await expect(box).to_have_value("Theirs.")


async def test_a_late_or_failed_read_does_not_undo_a_save_of_the_instructions(
    live: tuple[App, str], browser: Browser
) -> None:
    app, base_url = live
    await _crew_with_tasks(app)
    page = await signed_in(browser, base_url)
    await _open_squad(page)
    await page.get_by_role("tab", name="Settings").click()
    box = page.locator("#sp-instructions")
    save = page.locator("#sp-instructions-form button")
    await expect(save).to_be_enabled()
    fetched, release = asyncio.Event(), asyncio.Event()

    async def hold_one_then_fail(route: Route) -> None:
        if fetched.is_set():
            await route.abort()
            return
        answer = await route.fetch()  # from before the save
        fetched.set()
        await release.wait()
        await route.fulfill(response=answer)

    await page.route("**/squads/page?*", hold_one_then_fail)
    await page.evaluate("void (window.read = refreshPage())")
    await fetched.wait()
    await box.fill("Ship on Fridays.")
    async with page.expect_response("**/squads/instructions"):
        await save.click()
    await expect(box).to_have_value("Ship on Fridays.")
    release.set()
    await page.evaluate("window.read")
    await expect(box).to_have_value("Ship on Fridays.")

    # The saved text is what the next save says it replaces.
    await box.fill("Ship on Mondays.")
    async with page.expect_response("**/squads/instructions") as saved:
        await save.click()
    assert (await saved.value).status == 200
    [crew] = await _squads(app).all()
    assert squad_instructions_file(crew.key).read_text() == "Ship on Mondays.\n"
