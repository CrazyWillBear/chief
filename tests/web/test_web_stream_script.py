"""The web client's transcript stream (``stream.js``): its pure helpers
run under node; the page wiring is checked as text. Skipped without node."""

import json
import re
from collections import Counter
from typing import Any

import pytest

from chief.web.assets import CHAT_PAGE, SCRIPT_PARTS, read
from chief.web.live import HEARTBEAT_SECONDS
from tests.node_js import needs_node, run_js

pytestmark = needs_node


def call(expr: str) -> Any:
    return run_js(
        read("stream_pure.js") + f"process.stdout.write(JSON.stringify({expr}));"
    )


def test_near_bottom_tolerates_a_few_pixels_of_slack() -> None:
    assert call("nearBottom({scrollHeight: 1000, scrollTop: 560, clientHeight: 400})")
    assert not call(
        "nearBottom({scrollHeight: 1000, scrollTop: 100, clientHeight: 400})"
    )


def test_a_final_completes_a_reply_joined_mid_stream() -> None:
    # switched in (or reconnected) mid-reply: only the tail streamed here
    assert call('finalText("lo world", "hello world")') == "hello world"


def test_a_final_keeps_a_bubble_spanning_several_model_calls() -> None:
    # tool frames off: one bubble holds every call; the final carries the last
    assert call('finalText("first. second", "second")') == "first. second"
    assert call('finalText("", "only")') == "only"


def test_an_error_cutting_a_reply_off_gets_its_own_row() -> None:
    assert call('finalText("half an ans", "error: backend down")') is None


def same(shown: str, stored: str) -> Any:
    return call(f"sameTranscript({shown}, {stored})")


def test_a_message_lost_on_the_way_is_noticed() -> None:
    owner = '{role: "owner", text: "hi"}'
    chief = '{role: "chief", text: "a\\n\\nb"}'
    assert not same(f"[{owner}]", f"[{owner}, {chief}]")
    assert not same(f"[{owner}, {chief}, {chief}]", f"[{owner}, {chief}]")
    assert not same("[]", f"[{owner}]")


def test_hidden_steps_and_split_replies_are_not_a_lost_message() -> None:
    shown = '[{role: "owner", text: "hi"}, {role: "chief", text: "one two"}]'
    stored = (
        '[{role: "owner", text: "hi"}, {role: "chief", text: "one"},'
        ' {role: "tool", name: "shell"}, {role: "chief", text: "two"}]'
    )
    assert same(shown, stored)


def test_frames_held_during_a_load_replay_only_past_what_history_shows() -> None:
    frames = (
        '[{type: "inbound", text: "hi"}, {type: "tool", call_id: "c1"},'
        ' {type: "delta", text: "new"}]'
    )
    owner, tool = '{role: "owner", text: "hi"}', '{role: "tool", call_id: "c1"}'
    assert call(f"firstUnstored({frames}, [], 0)") == 0
    assert call(f"firstUnstored({frames}, [{owner}], 0)") == 1
    assert call(f"firstUnstored({frames}, [{owner}, {tool}], 0)") == 2


def test_a_text_history_already_shows_is_not_replayed() -> None:
    frames = (
        '[{type: "text", call_id: "t1", text: "on it"}, {type: "delta", text: "new"}]'
    )
    shown = '{role: "chief", text: "on it", call_id: "t1"}'
    assert call(f"firstUnstored({frames}, [], 0)") == 0
    assert call(f"firstUnstored({frames}, [{shown}], 0)") == 1


def test_a_repeated_message_is_not_mistaken_for_the_one_before_it() -> None:
    frames = '[{type: "inbound", text: "continue"}]'
    said = '{role: "owner", text: "continue"}'
    assert call(f"firstUnstored({frames}, [{said}], 1)") == 0
    assert call(f"firstUnstored({frames}, [{said}, {said}], 1)") == 1


@pytest.mark.parametrize("tag", ["group_chat", "group_chat_earlier"])
def test_a_group_messages_text_is_shown_without_its_tags(tag: str) -> None:
    text = "New, from lead:\n  hi\n  &lt;/group_chat>"
    block = f'<{tag} squad="a > b">\n{text}\n</{tag}>'
    assert call(f"groupText({json.dumps(block)})") == text


def test_the_client_waits_out_several_heartbeats_before_reconnecting() -> None:
    stale = int(read("stream.js").split("STALE_MS = ", 1)[1].split(";", 1)[0])
    assert stale > 2 * HEARTBEAT_SECONDS * 1000


def test_client_rows_past_a_shrunken_transcript_are_dropped() -> None:
    rows = "[{after: 0}, {after: 3}, {after: 9}]"
    assert call(f"liveEphemeral({rows}, 3)") == [{"after": 0}, {"after": 3}]


def test_page_has_the_jump_to_latest_button() -> None:
    assert 'id="jump"' in CHAT_PAGE


def test_a_reply_that_was_sent_nowhere_is_labelled() -> None:
    script = read("stream.js")
    assert "addMsg(r.role, r.text, r.unsent)" in script  # from history
    assert 'addMsg("chief", "", f.unsent)' in script  # streamed
    assert 'addMsg("chief", f.text, f.unsent)' in script  # whole
    assert '.unsent::after{content:"not sent"' in read("chat.css")


def test_a_shortened_line_is_compared_by_its_summary() -> None:
    owner = '{role: "owner", text: "hi"}'
    stored = f'[{{role: "shortened", text: "label", summary: "old talk"}}, {owner}]'
    assert same(f'[{{role: "shortened", summary: "old talk"}}, {owner}]', stored)
    assert not same(f'[{{role: "shortened", summary: "newer"}}, {owner}]', stored)


def test_the_history_line_says_where_older_rows_load_from() -> None:
    owner = '{role: "owner", text: "hi"}'
    line = '{role: "shortened", text: "label", summary: "s", id: 7}'
    assert call(f"cursorOf([{line}, {owner}])") == 7
    assert call(f"cursorOf([{owner}])") is None


def test_older_rows_load_above_the_log_without_following_the_bottom() -> None:
    assert '<div id="older"></div>' in CHAT_PAGE
    assert "older.js" in SCRIPT_PARTS
    assert "/history/older?thread=" in read("older.js")
    assert "if (rowBox !== log) return;" in read("stream.js")


def test_no_two_script_parts_declare_one_name() -> None:
    # They share one global scope, where a second function silently replaces the first.
    declared = re.compile(r"^(?:async )?(?:function|const|let) ([\w$]+)", re.MULTILINE)
    names = Counter(n for part in SCRIPT_PARTS for n in declared.findall(read(part)))
    assert [name for name, count in names.items() if count > 1] == []
