"""The web client's steps (``tools_pure.js``), run under node.
Skipped without node."""

from typing import Any

from chief.web.assets import read
from tests.node_js import needs_node, run_js

pytestmark = needs_node


def call(expr: str) -> Any:
    program = f"process.stdout.write(JSON.stringify({expr}));"
    return run_js(read("tools_pure.js") + program)


def test_a_folded_group_says_what_was_done_in_plain_words() -> None:
    assert call('groupLabel(["shell"])') == "Ran a command"
    assert call('groupLabel(["read_file", "shell", "shell"])') == (
        "Read a file, ran 2 commands"
    )
    assert call('groupLabel(["mcp_google_list_events"])') == "Used google list events"
    assert call("groupLabel([])") == "Thought it through"


def test_a_long_group_is_cut_short_and_a_verdict_label_kept_whole() -> None:
    assert call('groupLabel(["a", "b", "c", "d", "e"])') == (
        "Used a, used b, used c, and 2 more"
    )
    assert call('groupLabel(["approval #3 → yes"])') == "Approval #3 → yes"


def test_a_subagent_run_is_called_a_subagent() -> None:
    assert call('liveLabel("spawn_agent")') == "Starting a subagent"
    assert call('doneLabel("spawn_agent", 1)') == "started a subagent"
    assert call('doneLabel("spawn_agent", 3)') == "started 3 subagents"
    assert call("TOOL_TITLES.spawn_agent") == "Start a subagent"


def test_a_step_hint_is_its_telling_argument_on_one_line() -> None:
    assert call('callHint({timeout: 5, command: "ls \\n -la"})') == "ls -la"
    assert call('callHint({other: "x"})') == "x"
    assert call("callHint({n: 1})") == ""


def test_always_answers_show_only_when_a_rule_can_be_saved() -> None:
    assert call("cardAnswers(true).map((a) => a[0])") == [
        "yes",
        "always",
        "always everywhere",
        "no",
    ]
    assert call("cardAnswers(true).map((a) => a[1])") == [
        "Allow",
        "Always here",
        "Always everywhere",
        "Don\u2019t allow",
    ]
    assert call("cardAnswers(false).map((a) => a[0])") == ["yes", "no"]
    assert call("cardAnswers(true, undefined, true).map((a) => a[0])") == [
        "yes",
        "always",
        "no",
    ]


def test_a_member_tagged_card_says_its_always_saves_to_the_member() -> None:
    assert call('cardAnswers(true, "member a").map((a) => a[1])') == [
        "Allow",
        "Always in member a",
        "Always everywhere",
        "Don\u2019t allow",
    ]
