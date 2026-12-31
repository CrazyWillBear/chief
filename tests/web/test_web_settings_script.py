"""The settings panel's pure helpers (``settings_pure.js``), run under node.
Skipped without node. They use ``threadTitle`` and the tool words, so the
helpers they lean on load first."""

import json
from typing import Any

import pytest

from chief.web.assets import read
from tests.node_js import needs_node, run_js

pytestmark = needs_node


def call(expr: str) -> Any:
    program = f"process.stdout.write(JSON.stringify({expr}));"
    source = "".join(
        read(name)
        for name in (
            "buffers_pure.js",
            "tools_pure.js",
            "settings_pure.js",
            "permission_groups_pure.js",
        )
    )
    return run_js(source + program)


def test_a_built_in_tool_is_titled_by_what_it_does() -> None:
    assert call('toolTitle("read_file")') == "Read files"
    assert call('toolTitle("shell")') == "Run commands"
    assert call('toolTitle("restart")') == "Restart chief"
    assert call('toolTitle("text_owner")') == "Text you"


def test_an_mcp_tool_is_titled_by_its_plain_name_without_a_verb() -> None:
    assert call('toolTitle("mcp_google_list_events")') == "Google list events"


def tool(name: str, group: str = "Built in", **extra: Any) -> dict[str, Any]:
    return {"name": name, "group": group, "state": "on", "editable": True, **extra}


def said(name: str, *args: object) -> Any:
    return call(f"{name}({', '.join(json.dumps(arg) for arg in args)})")


def test_a_title_under_a_service_does_not_say_the_service_again() -> None:
    assert said("titleIn", tool("mcp_google_list_events", "google")) == "List events"
    assert said("titleIn", tool("shell")) == "Run commands"
    assert said("titleIn", tool("mcp_gone_tool", "MCP tools")) == "Gone tool"


def test_own_tools_stand_under_what_they_are_for_and_new_ones_under_chief() -> None:
    names = ["newly_made", "shell", "send_msg", "reply", "update"]
    gone = tool("mcp_gone_tool", "MCP tools")
    sections = said("ownSections", [*map(tool, names), tool("x", "google"), gone])
    assert [(head, [t["name"] for t in rows]) for head, rows in sections] == [
        ("Talking", ["reply", "send_msg"]),
        ("This computer", ["shell"]),
        ("chief itself", ["newly_made", "update"]),
        ("Not connected now", ["mcp_gone_tool"]),
    ]


def test_services_show_by_name_also_one_that_is_off_and_not_there() -> None:
    tools = [tool("shell"), tool("b", "maps"), tool("a", "google"), tool("c", "maps")]
    off = {"notion": "owner", "maps": "owner"}
    assert said("servicesHere", tools, off) == ["google", "maps", "notion"]


@pytest.mark.parametrize(
    ("search", "found"),
    [
        ("list ev", True),
        ("MCP_google", True),
        (" google ", True),
        ("maps", False),
        ("", True),
    ],
)
def test_the_search_finds_a_title_a_raw_name_or_a_service(
    search: str, found: bool
) -> None:
    events = tool("mcp_google_list_events", "google")
    assert said("findsTool", events, search) is found


def test_undoing_an_undo_all_puts_back_every_change() -> None:
    tools = [
        tool("shell", state="ask", changed=True),
        tool("reply", changed=False),
        tool("hidden", state="ask", changed=True, editable=False),
        tool("a", "maps", state="off", changed=True),
        tool("b", "maps", changed=True),
    ]
    picks = {"server:maps": "off", "shell": "ask", "b": "on"}
    assert said("picksNow", tools, {"maps": "owner"}) == picks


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
