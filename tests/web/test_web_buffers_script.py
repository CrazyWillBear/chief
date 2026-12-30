"""The web client's buffer sidebar (``buffers.js``): pure helpers under
node, page wiring as text. Skipped without node."""

import json
from typing import Any

import pytest

from chief.persistence.session_files import session_dir, tidy_key
from chief.squads.text import _KEPT_NAMES, clean_name
from chief.web.assets import CHAT_PAGE, read
from tests.node_js import needs_node, run_js

pytestmark = needs_node


def call(expr: str) -> Any:
    program = f"process.stdout.write(JSON.stringify({expr}));"
    return run_js(read("buffers_pure.js") + program)


def test_every_unguarded_chat_but_main_offers_delete_matching_the_server() -> None:
    assert call('deletable({thread: "web:scratch", channel: "web"})')
    assert call('deletable({thread: "+15551234567", channel: "imessage"})')
    assert call('deletable({thread: "cli:home", channel: "cli"})')
    assert not call('deletable({thread: "web:main", channel: "web"})')
    assert not call('deletable({thread: "web:a", channel: "web", shielded: true})')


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


def test_a_new_chats_name_is_one_the_server_never_tidies() -> None:
    """Else its first message would start another chat than the one on screen."""
    for space in ("\\x1c", "\\x85", "\\u00a0", "\\ufeff", "\\t "):
        key = call(f'chatKey(" a{space}b ", [])')
        assert key == tidy_key(key) == "web:a b"


@pytest.mark.parametrize(
    ("text", "name"),
    [
        ("Remind me: buy milk", "Remind me buy milk"),
        ('Say "hello" to Sam', "Say hello to Sam"),
        ("- buy milk", "buy milk"),
        ("a\u200bb \u00ad\ue000c", "ab c"),
        ('":"', "Chat"),
        ("Owner!", "Chat"),
        ("The  owner", "Chat"),
        ("everyone", "Chat"),
        ("ALL", "Chat"),
        ("You!", "Chat"),
        ("all hands", "all hands"),
    ],
)
def test_a_first_message_names_a_chat_as_the_server_allows(
    text: str, name: str
) -> None:
    """Else that message would be refused, for a name its sender never chose."""
    key = call(f"chatKey({json.dumps(text)}, [])")
    assert key == f"web:{name}" == f"web:{clean_name(name)}"


def test_the_page_keeps_the_same_names_as_the_server() -> None:
    assert set(call("KEPT_NAMES")) == _KEPT_NAMES


def test_a_chat_can_never_be_named_onto_the_primary_or_a_draft() -> None:
    assert call('chatKey("main", ["web:main"])') == "web:main 2"
    assert call("chatKey(threadTitle(DRAFT), [DRAFT])") != call("DRAFT")


def test_sidebar_times_read_the_servers_naive_utc() -> None:
    now = 'Date.parse("2026-01-02T12:00:00Z")'
    assert call(f'ago("2026-01-02T11:55:00", {now})') == "5m"
    assert call(f'ago("2026-01-02T09:00:00+00:00", {now})') == "3h"
    assert call(f'ago("2025-12-30T12:00:00", {now})') == "3d"


def test_a_time_in_epoch_seconds_reads_as_its_iso_time_does() -> None:
    now = 'Date.parse("2026-01-02T12:00:00Z")'
    assert call(f"agoAt({now} / 1000 - 10800, {now})") == "3h"
    assert call(f"agoAt({now} / 1000 - 10800.5, {now})") == "3h"


def test_page_has_a_drawer_toggle_and_working_line() -> None:
    assert 'id="menu"' in CHAT_PAGE
    assert 'id="working"' in CHAT_PAGE


def test_pinned_chats_lead_and_each_group_keeps_its_usual_order() -> None:
    rows = "[{t:1}, {t:2, pinned:true}, {t:3}, {t:4, pinned:true}]"
    both = f"((r) => [sidebarOrder(r), r].map((l) => l.map((s) => s.t)))({rows})"
    assert call(both) == [[2, 4, 1, 3], [1, 2, 3, 4]]


SITE = '{name: "site", leader: "web:lead", members: ["web:a", "web:b"]}'
SHOP = '{name: "shop", leader: "web:shop", members: []}'
SQUADS = f"[{SITE}, {SHOP}]"


def move(frm: str, to: dict[str, Any]) -> Any:
    return call(f'squadMove({SQUADS}, "{frm}", {json.dumps(to)})')


def order(rows: str, squads: str = SQUADS) -> list[str]:
    threads: list[str] = call(f"sidebarOrder({rows}, {squads}).map((s) => s.thread)")
    return threads


def test_a_squad_lists_its_leader_first_then_members_in_join_order() -> None:
    rows = (
        '[{thread: "web:b"}, {thread: "web:lead"}, '
        '{thread: "web:x"}, {thread: "web:a"}]'
    )
    assert order(rows) == ["web:lead", "web:a", "web:b", "web:x"]


def test_a_squad_sits_where_its_newest_session_would() -> None:
    rows = (
        '[{thread: "web:x"}, {thread: "web:b"}, '
        '{thread: "web:lead"}, {thread: "web:a"}]'
    )
    assert order(rows) == ["web:x", "web:lead", "web:a", "web:b"]


def test_a_missing_member_session_is_skipped() -> None:
    rows = '[{thread: "web:a"}, {thread: "web:lead"}]'
    assert order(rows) == ["web:lead", "web:a"]


def test_a_pinned_leader_lifts_the_whole_squad() -> None:
    rows = (
        '[{thread: "web:x"}, {thread: "web:b"}, {thread: "web:lead", pinned: true},'
        ' {thread: "web:a"}]'
    )
    assert order(rows) == ["web:lead", "web:a", "web:b", "web:x"]


def test_a_pinned_member_does_not_lift_its_squad() -> None:
    rows = (
        '[{thread: "web:x"}, {thread: "web:b", pinned: true}, {thread: "web:lead"},'
        ' {thread: "web:a"}]'
    )
    assert order(rows) == ["web:x", "web:lead", "web:a", "web:b"]


def test_sorting_leaves_the_sessions_as_they_were() -> None:
    rows = '[{thread: "web:x"}, {thread: "web:lead", pinned: true}]'
    both = (
        f"((r) => [sidebarOrder(r, {SQUADS}).length, r.map((s) => s.thread)])({rows})"
    )
    assert call(both) == [2, ["web:x", "web:lead"]]


def test_a_move_out_of_a_squad_removes_a_member_or_asks_its_leader() -> None:
    assert move("web:a", {"out": True}) == {
        "path": "remove",
        "body": {"squad": "site", "session": "web:a"},
    }
    assert move("web:shop", {"out": True}) == {"leaderLeaves": call(f"{SHOP}")}
    asked = move("web:lead", {"out": True})
    assert asked == {"leaderLeaves": call(f"{SITE}")}
    assert move("web:x", {"out": True}) is None


def test_a_move_onto_a_squad_adds_and_onto_its_own_squad_does_nothing() -> None:
    assert move("web:x", {"squad": "site"}) == {
        "path": "add",
        "body": {"squad": "site", "session": "web:x"},
    }
    assert move("web:a", {"squad": "site"}) is None
    assert move("web:a", {"thread": "web:b"}) is None
    assert move("web:x", {"thread": "web:a"}) == {
        "path": "add",
        "body": {"squad": "site", "session": "web:x"},
    }


def test_a_move_onto_a_lone_chat_makes_a_squad_led_by_it() -> None:
    assert move("web:x", {"thread": "web:y"}) == {
        "path": "create",
        "body": {"leader": "web:y", "member": "web:x"},
    }
    assert move("web:x", {"thread": "web:x"}) is None


def test_a_member_dropped_on_a_lone_chat_goes_to_the_service_to_refuse() -> None:
    assert move("web:a", {"thread": "web:y"}) == {
        "path": "create",
        "body": {"leader": "web:y", "member": "web:a"},
    }


def test_a_status_says_its_words_and_an_unknown_one_says_none() -> None:
    assert call('statusWords({status: "needs_you", reason: "x"})') == "Needs you"
    assert call('statusWords({status: "idle", reason: ""})') == "Idle"
    assert call("statusWords(undefined)") == ""


def test_a_status_line_gives_the_reason_and_says_error_once() -> None:
    assert call('statusLine({status: "waiting", reason: "x"})') == "Waiting: x"
    assert call('statusLine({status: "working", reason: ""})') == "Working"
    assert call('statusLine({status: "error", reason: "error: down"})') == "Error: down"
    assert call('statusLine({status: "idle", reason: ""})') == "Idle"
    assert call("statusLine(undefined)") == ""


def ranked(*statuses: str | None) -> list[str]:
    """The order of chats a, b, c... with these statuses; None is one never read."""
    threads = [chr(ord("a") + i) for i in range(len(statuses))]
    known = {t: {"status": s} for t, s in zip(threads, statuses, strict=True) if s}
    shown: list[str] = call(f"byUrgency({json.dumps(threads)}, {json.dumps(known)})")
    return shown


def test_a_folded_squad_leads_with_the_most_urgent_chats() -> None:
    assert ranked("waiting", "stopped", "working", "error", "needs_you") == [
        *("e", "d", "c", "b", "a")
    ]
    assert ranked("working", "working", "working", "needs_you")[0] == "d"


def test_chats_of_the_same_status_keep_their_squads_order() -> None:
    assert ranked("working", "error", "working", "error") == ["b", "d", "a", "c"]


def test_a_folded_squad_leaves_out_idle_chats() -> None:
    assert ranked("idle", "working", None) == ["b"]


def test_an_icon_letter_is_the_first_character_even_of_an_emoji_name() -> None:
    assert call('initialOf("Plan")') == "P"
    assert call('initialOf("🙂 hi")') == "🙂"
    assert call('initialOf("")') == "?"


def test_learning_names_reports_only_a_change_and_drops_one_no_longer_given() -> None:
    assert call(
        """(() => {
        const first = learnNames([{thread: "chat1", name: "Old"}]);
        const again = learnNames([{thread: "chat1", name: "Old"}]);
        const renamed = learnNames([{thread: "chat1", name: "New"}]);
        learnNames([{thread: "chat2"}]);
        const kept = threadTitle("chat1");
        const dropped = learnNames([{thread: "chat1"}]);
        return [first, again, renamed, kept, dropped, threadTitle("chat1")];
    })()"""
    ) == [True, False, True, "New", True, "chat1"]


def test_a_server_name_titles_its_chat_but_not_main_or_a_draft() -> None:
    assert call(
        """(() => {
        learnNames([{thread: "chat123456789", name: "Family (group)"},
                    {thread: "web:main", name: "Ana"}, {thread: DRAFT, name: "Ana"}]);
        return [threadTitle("chat123456789"), threadTitle("web:main"),
                threadTitle(DRAFT)];
    })()"""
    ) == ["Family (group)", "Main", "New chat"]


def test_a_group_without_a_name_keeps_its_group_title() -> None:
    assert call('threadTitle("0123456789abcdef0123456789abcdef")') == "Group 0123"


def test_a_server_text_naming_a_chat_shows_its_label_wherever_it_names_it() -> None:
    assert call(
        """(() => {
        learnNames([{thread: "+15551234567", name: "Ana"}]);
        return [shownAs("+15551234567"), shownAs("for your answer in +15551234567"),
                shownAs("the leader +15551234567"), shownAs("member +15551234567"),
                shownAs("proxy down"), shownAs("the owner"),
                statusLine({status: "waiting",
                            reason: "for your answer in +15551234567"})];
    })()"""
    ) == [
        "Ana",
        "for your answer in Ana",
        "the leader Ana",
        "member Ana",
        "proxy down",
        "the owner",
        "Waiting: for your answer in Ana",
    ]


def test_a_refresh_keeps_every_chat_the_server_has_not_stored_yet() -> None:
    assert call(
        """(() => {
        const sessions = [{thread: "web:a", count: 2}, {thread: "web:new"},
                          {thread: DRAFT, draft: true}, {thread: "web:gone", count: 1},
                          {thread: "web:stored"}];
        return unsavedChats(sessions, [{thread: "web:a", count: 3},
                                       {thread: "web:stored", count: 1}])
          .map((s) => s.thread);
    })()"""
    ) == ["web:new", "web:(new chat)"]


def test_the_sidebar_is_read_from_the_server_each_minute() -> None:
    main = read("main.js")
    assert "setInterval(loadSessions, 60000)" in main
    assert "setInterval(renderBuffers" not in main


def test_a_fetch_learns_names_and_repaints_an_open_squad_page() -> None:
    buffers = read("buffers.js")
    assert "learnNames(fetched || [])" in buffers
    assert "pageSig = {}; refreshPage()" in buffers


def test_the_header_tooltip_is_an_imessage_id_and_empty_on_a_squad_page() -> None:
    assert 'el("title").title = s && s.channel !== "web" ? state.current : ""' in read(
        "main.js"
    )
    assert 'el("title").title = ""' in read("squad_page.js")
