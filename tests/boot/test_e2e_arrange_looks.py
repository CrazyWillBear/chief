"""What a drag in the sidebar shows while it is on (#628), as the approved mockup has
it: the card under the pointer, the faded row, the pinned edge, the tint on a box, the
line's end, the take-out box's words and the label. Opt-in: marked ``browser``."""

import pytest
from playwright.async_api import Browser, FloatRect, Locator, Page, expect

from chief.boot.app import App
from tests.boot.browser import hold_over
from tests.boot.test_e2e_arrange import _chat, _leaves, _open, _phone, _squad_page
from tests.boot.test_e2e_squads import _squad, _squads, browser, live, provider

__all__ = ["browser", "live", "provider"]  # fixtures

pytestmark = [
    pytest.mark.browser,
    pytest.mark.timeout(120),
    pytest.mark.asyncio(loop_scope="module"),  # the loop its Chromium runs on
]


async def _style(node: Locator, name: str, pseudo: str = "") -> str:
    read = "(n, [name, pseudo]) => getComputedStyle(n, pseudo || null)[name]"
    value: str = await node.evaluate(read, [name, pseudo])
    return value


def _overlap(a: FloatRect, b: FloatRect) -> bool:
    return a["y"] < b["y"] + b["height"] and b["y"] < a["y"] + a["height"]


async def test_a_drag_carries_a_card_fades_its_row_and_marks_the_pinned_edge(
    live: tuple[App, str], browser: Browser
) -> None:
    app, base_url = live
    page = await _open(app, browser, base_url)
    await _chat(page, "main").locator(".pin").click()
    await expect(page.locator("#buflist li.pinned")).to_have_count(1)

    await hold_over(page, _chat(page, "a"), _chat(page, "c"), 0.1)
    card = page.locator("#dragghost")
    await expect(card).to_be_visible()
    await expect(card).to_contain_text("a")
    assert await _style(_chat(page, "a").locator(".open"), "opacity") == "0.3"
    edge = page.locator("#buflist li[data-edge]")
    await expect(edge).to_have_attribute("data-thread", "web:d")
    assert await _style(edge, "content", "::before") == '"pinned above"'
    # A line has a ring at its start.
    line = await _style(_chat(page, "c"), "backgroundImage", "::after")
    assert "radial-gradient" in line
    await expect(page.locator("#drag-words")).to_have_text("Move here")

    await page.keyboard.press("Escape")
    await page.mouse.up()
    await expect(card).to_be_hidden()
    marked = page.locator("#buflist [data-edge], #buflist .moving")
    await expect(marked).to_have_count(0)


async def test_a_box_is_tinted_and_says_who_leads_and_what_is_lost(
    live: tuple[App, str], browser: Browser
) -> None:
    app, base_url = live
    page = await _open(app, browser, base_url)
    await _squads(app).set_proxy("web:a", "web:main")
    await page.evaluate("() => loadSessions()")

    await hold_over(page, _chat(page, "a"), _chat(page, "c"), 0.5)
    await expect(_chat(page, "c")).to_have_attribute("data-drop", "ready")
    assert await _style(_chat(page, "c"), "backgroundColor", "::after") != (
        "rgba(0, 0, 0, 0)"
    )
    await expect(page.locator("#drag-words")).to_have_text("Make a squad with c")
    said = "c leads it. a loses its proxy"
    await expect(page.locator("#drag-sub")).to_have_text(said)
    await page.keyboard.press("Escape")
    await page.mouse.up()


async def test_joining_tints_the_squad_and_the_last_member_is_asked_by_name(
    live: tuple[App, str], browser: Browser
) -> None:
    app, base_url = live
    page = await _squad_page(app, browser, base_url)
    await hold_over(page, _chat(page, "c"), _squad(page, "crew"), 0.5)
    await expect(_squad(page, "crew")).to_have_attribute("data-drop", "ready")
    await expect(page.locator("#buflist [data-tint]")).to_have_count(4)
    await page.keyboard.press("Escape")
    await page.mouse.up()
    await expect(page.locator("#buflist [data-tint]")).to_have_count(0)

    await _leaves(page, base_url, "web:d", ["web:a"])
    await expect(page.locator("#buflist li.member")).to_have_count(1)
    await hold_over(page, _chat(page, "a"), _chat(page, "main"), 0.1)
    out = page.locator("#dragout")
    await expect(out).to_have_text("Drop here to take it out of crew")
    await expect(page.locator("#drag-sub")).to_have_text(
        "Last member: this deletes the squad (asks first)"
    )
    await page.mouse.up()
    ask = page.locator("#ask")
    await expect(ask.locator("#ask-title")).to_have_text("Delete squad crew?")
    await expect(ask).to_contain_text("last member")
    await expect(ask).to_contain_text("Instructions.md")
    await expect(ask.get_by_role("button", name="Take out and delete")).to_be_visible()


async def test_on_a_phone_a_refusal_covers_no_row_it_is_about(
    live: tuple[App, str], browser: Browser
) -> None:
    app, base_url = live
    page, finger = await _phone(app, browser, base_url)
    label = page.locator("#draglabel")
    await finger.down(_chat(page, "main"))
    await expect(page.locator("#dragghost")).to_be_visible()
    for target in ("a", "d"):
        await finger.to(_chat(page, target), 0.5)
        await expect(_chat(page, target)).to_have_attribute("data-drop", "no")
        said, row = await label.bounding_box(), await _chat(page, target).bounding_box()
        assert said and row and not _overlap(said, row)
        assert said["x"] >= 0 and said["x"] + said["width"] <= 390
    # Outlined, its words in the colour of its edge.
    red = await _style(label, "color")
    assert await _style(label, "borderTopColor") == red
    assert await _style(label, "borderTopStyle") == "solid"
    assert await _style(label, "backgroundColor") != red
    await finger.up()


async def test_the_take_out_box_keeps_to_one_line_on_a_phone(
    live: tuple[App, str], browser: Browser
) -> None:
    app, base_url = live
    page = await _squad_page(app, browser, base_url)
    await page.set_viewport_size({"width": 390, "height": 844})
    await page.locator("#menu").click()
    await page.wait_for_function("() => document.getAnimations().length === 0")
    await _lines(page, "crew")


async def _lines(page: Page, squad: str) -> None:
    await hold_over(page, _chat(page, "a"), _chat(page, "main"), 0.1)
    out = page.locator("#dragout")
    await expect(out).to_have_text(f"Drop here to take it out of {squad}")
    box = await out.bounding_box()
    assert box and box["height"] < 2 * 24 + 2 * 12
    assert await _style(out, "whiteSpace") == "nowrap"
    await page.keyboard.press("Escape")
    await page.mouse.up()
