"""The web client's buffer sidebar (``buffers.js``): pure helpers under
node, page wiring as text. Skipped without node."""

from typing import Any

from chief.persistence.session_files import session_dir
from chief.web.assets import CHAT_PAGE, read
from tests.node_js import needs_node, run_js

pytestmark = needs_node


def call(expr: str) -> Any:
    program = f"process.stdout.write(JSON.stringify({expr}));"
    return run_js(read("buffers_pure.js") + program)


def test_only_web_scratch_buffers_offer_delete_matching_the_server() -> None:
    assert call('deletable({thread: "web:scratch", channel: "web"})')
    assert not call('deletable({thread: "web:main", channel: "web"})')
    assert not call('deletable({thread: "+15551234567", channel: "imessage"})')


def test_a_sidebar_snippet_drops_markdown_marks_and_line_breaks() -> None:
    text = "## Done\\n\\n**Disk** is `fine` \\u2014 [see](http://x)\\n- a"
    assert call(f'plainSnippet("{text}")') == "Done Disk is fine — see a"


def test_a_new_chat_is_named_by_its_first_message() -> None:
    assert call('chatKey("Plan the\\n trip?", [])') == "web:Plan the trip"
    assert call('chatKey("Plan the trip", ["web:plan the trip"])') == (
        "web:Plan the trip 2"
    )
    assert call('chatKey("/help", [])') == "web:Chat"
    long = call(f'chatKey("{"word " * 30}", [])')
    assert len(long) <= 44 and long.endswith("word")


def test_any_first_message_gives_a_name_the_server_can_store() -> None:
    for text in ("会" * 60, "😀" * 60, "A" * 60, "é " * 60, "a" * 39 + "😀b"):
        key = call(f'chatKey("{text}", [])')
        assert key.startswith("web:") and key[4:] in text
        assert len(session_dir(key).name) < 200


def test_a_chat_can_never_be_named_onto_the_primary_or_a_draft() -> None:
    assert call('chatKey("main", ["web:main"])') == "web:main 2"
    assert call("chatKey(threadTitle(DRAFT), [DRAFT])") != call("DRAFT")


def test_sidebar_times_read_the_servers_naive_utc() -> None:
    now = 'Date.parse("2026-01-02T12:00:00Z")'
    assert call(f'ago("2026-01-02T11:55:00", {now})') == "5m"
    assert call(f'ago("2026-01-02T09:00:00+00:00", {now})') == "3h"
    assert call(f'ago("2025-12-30T12:00:00", {now})') == "3d"


def test_page_has_a_drawer_toggle_and_working_line() -> None:
    assert 'id="menu"' in CHAT_PAGE
    assert 'id="working"' in CHAT_PAGE


def test_pinned_chats_lead_and_each_group_keeps_its_usual_order() -> None:
    rows = "[{t:1}, {t:2, pinned:true}, {t:3}, {t:4, pinned:true}]"
    both = f"((r) => [sidebarOrder(r), r].map((l) => l.map((s) => s.t)))({rows})"
    assert call(both) == [[2, 4, 1, 3], [1, 2, 3, 4]]
