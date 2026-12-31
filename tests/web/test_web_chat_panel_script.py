"""The chat panel's pure helpers (``chat_panel_pure.js``), run under node. Skipped
without node."""

import json
from typing import Any

import pytest

from chief.web.assets import read
from tests.node_js import needs_node, run_js

pytestmark = needs_node

FILES = (
    "buffers_pure.js",
    "tools_pure.js",
    "settings_pure.js",
    "permission_groups_pure.js",
    "chat_panel_pure.js",
)
TOOLS: list[dict[str, Any]] = [
    {"name": "reply", "server": None, "powerful": False},
    {"name": "read_file", "server": None, "powerful": False},
    {"name": "shell", "server": None, "powerful": True},
    {"name": "mcp_mail_read", "server": "mail", "powerful": False},
    {"name": "mcp_mail_send", "server": "mail", "powerful": False},
]


def group(name: str, *allow: str, chats: str = "own", **extra: Any) -> dict[str, Any]:
    return {
        "name": name,
        "color": "blue",
        "allow": [*allow],
        "deny": [],
        "permissions": {"chats": chats},
        **extra,
    }


def page(*groups: dict[str, Any]) -> dict[str, Any]:
    names = [tool["name"] for tool in TOOLS]
    return {"tools": TOOLS, "patterns": {"*": names}, "groups": [*groups]}


def call(name: str, *args: object) -> Any:
    given = ", ".join(json.dumps(arg) for arg in args)
    source = "".join(read(file) for file in FILES)
    return run_js(f"{source}process.stdout.write(JSON.stringify({name}({given})));")


def marks(groups: list[dict[str, Any]], names: list[str]) -> tuple[Any, list[str], int]:
    said = call("rankMarks", page(*groups), names)
    top = said["top"] and said["top"]["name"]
    return top, [dot["name"] for dot in said["dots"]], said["more"]


def test_the_mark_is_the_top_group_then_each_that_adds_something() -> None:
    groups = [
        group("full", "*"),
        group("files", "reply", "read_file"),
        group("talk", "reply"),
        group("mail", "server:mail"),
    ]
    # The page's order counts, not the chat's.
    assert marks(groups, ["mail", "talk", "files"]) == ("files", ["mail"], 0)
    assert marks(groups, ["talk", "full"]) == ("full", [], 0)
    assert marks(groups, ["gone"]) == (None, [], 0)


def test_a_group_that_reads_all_chats_or_an_absent_service_adds_something() -> None:
    groups = [
        group("files", "reply", "read_file"),
        group("calendar", "server:calendar"),
        group("reader", "reply", chats="all"),
        group("again", "reply", "server:calendar", chats="all"),
    ]
    every = [g["name"] for g in groups]
    assert marks(groups, every) == ("files", ["calendar", "reader"], 0)


def test_a_group_of_permissions_alone_adds_them() -> None:
    online = {"chats": None, "internet": "yes"}
    groups = [
        group("files", "read_file"),
        group("online", permissions=online),
        group("again", "read_file", permissions=online),
        group("subagents", deny=["read_file"], permissions=online),
    ]
    every = [g["name"] for g in groups]
    assert marks(groups, every) == ("files", ["online"], 0)


def test_in_total_names_every_permission_and_an_opt_in_tool_that_is_on() -> None:
    maps = [
        {"name": f"mcp_maps_{n}", "server": "maps", "powerful": False, "opt_in": True}
        for n in ("find", "route")
    ]
    shown = page(group("full", "*"))
    shown["tools"] = [*TOOLS, *maps]

    def total(*on: str) -> object:
        names = [tool["name"] for tool in TOOLS] + [*on]
        return call(
            "inTotal",
            shown,
            {
                "groups": [{"name": "full"}],
                "tools": [{"name": name, "state": "on"} for name in names],
                "permissions": {
                    "chats": {"now": "own"},
                    "internet": {"now": "yes"},
                    "files": {"now": "any"},
                },
            },
        )

    reach = "Can use the internet from the terminal without asking. Can reach any file."
    assert total() == f"Can use every tool. Leaves out Maps. {reach}"
    assert total("mcp_maps_find", "mcp_maps_route") == f"Can use every tool. {reach}"


def test_past_six_marks_the_rest_are_counted() -> None:
    groups = [group(f"g{n}", f"server:s{n}") for n in range(9)]
    names = [g["name"] for g in groups]
    top, dots, more = marks(groups, names)
    assert (top, len(dots), more) == ("g0", 5, 3)
    assert marks(groups, names[:6]) == ("g0", names[1:6], 0)


@pytest.mark.parametrize(
    ("names", "words"),
    [
        ([], "No permission group"),
        (["talk"], "Permission group: talk"),
        (
            ["gone", "talk", "files"],
            "Permission groups: files, talk, gone (no longer exists)",
        ),
    ],
)
def test_the_mark_is_said_in_words(names: list[str], words: str) -> None:
    shown = page(group("files", "read_file"), group("talk", "reply"))
    assert call("rankWords", shown, [{"name": name} for name in names]) == words


@pytest.mark.parametrize(
    ("groups", "on", "reads", "words"),
    [
        ([], [], False, "Can’t use any tool."),
        (
            ["mail"],
            ["reply", "mcp_mail_read", "mcp_mail_send"],
            False,
            "Can reply in the chat, and use all of Mail.",
        ),
        (["mail"], ["mcp_mail_read"], False, "Can use some of Mail."),
        (
            ["full"],
            ["reply", "read_file", "mcp_mail_read", "mcp_mail_send"],
            True,
            "Can use every tool, but not run commands. Can read all chats’ messages.",
        ),
        # Tools set to On here count like a group's.
        ([], [tool["name"] for tool in TOOLS], False, "Can use every tool."),
    ],
)
def test_in_total_counts_the_groups_and_what_was_changed_here(
    groups: list[str], on: list[str], reads: bool, words: str
) -> None:
    settings = {
        "groups": [{"name": name} for name in groups],
        "tools": [
            {"name": t["name"], "state": "ask" if t["name"] in on else "off"}
            for t in TOOLS
        ],
        "permissions": {"chats": {"now": "all" if reads else "own"}},
    }
    shown = page(group("full", "*"), group("mail", "server:mail"))
    assert call("inTotal", shown, settings) == words


@pytest.mark.parametrize(
    ("entry", "words", "changed"),
    [
        ({"set": None, "now": "own", "from": []}, "the default", False),
        ({"set": None, "now": "all", "from": ["full"]}, "from full", False),
        ({"set": "own", "now": "own", "from": ["full"]}, "Changed here", True),
    ],
)
def test_a_permission_says_where_it_comes_from(
    entry: dict[str, Any], words: str, changed: bool
) -> None:
    assert call("permissionFrom", entry) == {"words": words, "changed": changed}
