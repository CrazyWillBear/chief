"""The settings panel's pure helpers (``settings_pure.js``), run under node.
Skipped without node."""

from typing import Any

from chief.web.assets import read
from tests.node_js import needs_node, run_js

pytestmark = needs_node


def call(expr: str) -> Any:
    program = f"process.stdout.write(JSON.stringify({expr}));"
    return run_js(read("settings_pure.js") + program)


def test_an_mcp_tool_is_grouped_apart_from_the_built_in_ones() -> None:
    assert call('toolGroup("mcp_google_list_events")') == "MCP tools"
    assert call('toolGroup("shell")') == "Built in"


def test_the_filter_matches_any_part_of_a_name_whatever_the_case() -> None:
    assert call('matchesFilter("read_file", "FILE")') is True
    assert call('matchesFilter("read_file", "  read ")') is True
    assert call('matchesFilter("shell", "file")') is False
    assert call('matchesFilter("shell", "")') is True
