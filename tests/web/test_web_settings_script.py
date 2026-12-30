"""The settings panel's pure helpers (``settings_pure.js``), run under node.
Skipped without node. They use ``threadTitle`` and the tool words, so the
helpers they lean on load first."""

from typing import Any

from chief.web.assets import read
from tests.node_js import needs_node, run_js

pytestmark = needs_node


def call(expr: str) -> Any:
    program = f"process.stdout.write(JSON.stringify({expr}));"
    source = "".join(
        read(name) for name in ("buffers_pure.js", "tools_pure.js", "settings_pure.js")
    )
    return run_js(source + program)


def test_a_built_in_tool_is_titled_by_what_it_does() -> None:
    assert call('toolTitle("read_file")') == "Read files"
    assert call('toolTitle("shell")') == "Run commands"
    assert call('toolTitle("restart")') == "Restart chief"
    assert call('toolTitle("text_owner")') == "Text you"


def test_an_mcp_tool_is_titled_by_its_plain_name_without_a_verb() -> None:
    assert call('toolTitle("mcp_google_list_events")') == "Google list events"


def test_built_in_tools_group_first_then_each_server_by_name() -> None:
    tools = [
        {"group": "google"},
        {"group": "Built in"},
        {"group": "MCP tools"},
        {"group": "Built in"},
    ]
    assert call(f"groupOrder({tools})") == ["Built in", "google", "MCP tools"]


def test_the_filter_matches_a_title_or_a_raw_name_whatever_the_case() -> None:
    assert call('matchesFilter("read_file", "FILE")') is True
    assert call('matchesFilter("read_file", "  read ")') is True
    assert call('matchesFilter("read_file", "read files")') is True
    assert call('matchesFilter("shell", "file")') is False
    assert call('matchesFilter("shell", "")') is True


def test_a_tool_taken_by_another_chat_names_that_chat() -> None:
    assert call('takenBy("web:notes")') == "Taken by notes"
    assert call('takenBy("owner")') == ""
    assert call('takenBy("")') == ""
