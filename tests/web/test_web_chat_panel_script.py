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


def marks(
    groups: list[dict[str, Any]], names: list[str], others: bool = False
) -> tuple[Any, list[str], int]:
    said = call("rankMarks", page(*groups), names, others)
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


def test_reaching_any_file_adds_something_only_where_others_write() -> None:
    """The owner's own chats reach any file anyway."""
    groups = [group("files", "read_file"), group("any", permissions={"files": "any"})]
    names = ["files", "any"]
    assert marks(groups, names) == ("files", [], 0)
    assert marks(groups, names, others=True) == ("files", ["any"], 0)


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


def chat(
    on: dict[str, str], tools: list[dict[str, Any]] | None = None, **reach: Any
) -> dict[str, Any]:
    """A chat's settings, with the state of each tool that isn't off."""
    now = {"chats": "own", "internet": "ask", "files": "own"}
    given = {name: {"now": value} for name, value in now.items()}
    return {
        "tools": [
            {
                "name": t["name"],
                "group": t["server"] or "Built in",
                "state": on.get(t["name"], "off"),
                "fixed": False,
            }
            for t in tools or TOOLS
        ],
        "permissions": {**given, **{k: v for k, v in reach.items() if k in now}},
        "other_people": reach.get("others", False),
    }


ALL_ON = {t["name"]: "on" for t in TOOLS}


@pytest.mark.parametrize(
    ("on", "can", "count"),
    [
        ({}, "has no tools.", "0 of 5 tools."),
        (ALL_ON, "can use every tool.", "5 of 5 tools."),
        (
            {"reply": "on", "mcp_mail_read": "ask", "mcp_mail_send": "ask"},
            "can reply in this chat, and use all of Mail.",
            "3 of 5 tools, 2 ask first.",
        ),
        (
            {"mcp_mail_read": "ask"},
            "can use some of Mail.",
            "1 of 5 tools, 1 asks first.",
        ),
        # The powerful ones first.
        (
            {"reply": "on", "read_file": "on", "shell": "on"},
            "can run commands, reply in this chat, and read files.",
            "3 of 5 tools.",
        ),
    ],
)
def test_in_total_says_what_the_chat_can_do_and_how_many_tools(
    on: dict[str, str], can: str, count: str
) -> None:
    assert call("inTotal", page(), chat(on)) == {"can": can, "count": count}


def test_in_total_counts_what_it_has_no_room_to_name() -> None:
    names = ["shell", "write_file", "edit_file", "monitor", "schedule", "reply"]
    own = [{"name": n, "server": None, "powerful": n != "reply"} for n in names]
    services = [
        {"name": f"mcp_s{n}_x", "server": f"s{n}", "powerful": False} for n in range(4)
    ]
    off = {"name": "off", "server": None, "powerful": False}
    tools: list[dict[str, Any]] = [*own, *services, off]
    on = {t["name"]: "on" for t in tools[:-1]}
    said = call("inTotal", {**page(), "tools": tools}, chat(on, tools))
    assert said["can"] == (
        "can run commands, write files, edit files, do 3 more things, "
        "and use 4 services."
    )


def test_in_total_names_the_terminal_first_whatever_order_tools_come_in() -> None:
    names = ["switch_model", "monitor", "edit_file", "write_file", "shell"]
    tools = [{"name": n, "server": None, "powerful": True} for n in names]
    on = {name: "on" for name in names}
    said = call(
        "inTotal", {**page(), "tools": [*tools, TOOLS[0]]}, chat(on, tools + [TOOLS[0]])
    )
    assert said["can"].startswith("can run commands, write files, edit files, ")


def test_in_total_names_each_permission_that_does_something() -> None:
    reach = {
        "chats": {"now": "all"},
        "internet": {"now": "yes"},
        "files": {"now": "any"},
    }

    def says(on: dict[str, str], **more: Any) -> str:
        can: str = call("inTotal", page(), chat(on, **{**reach, **more}))["can"]
        return can.partition(". ")[2]

    chats = "Can read all chats\u2019 messages."
    online = "Can use the internet from the terminal without asking."
    terminal = {"shell": "on", "read_file": "on"}
    assert says(terminal) == f"{chats} {online}"  # any file is an own chat's default
    assert says(terminal, others=True) == f"{chats} {online} Can reach any file."
    assert says({"read_file": "on"}, others=True) == "Can reach any file."
    assert says({"reply": "on"}, others=True) == ""
    # Without a sandbox it can't be set, so it says nothing of the internet.
    unset = {"now": "yes", "unset": "Can't be set"}
    assert says(terminal, internet=unset) == chats


@pytest.mark.parametrize(
    ("others", "unset", "said"),
    [
        (False, None, "aren\u2019t held to this"),
        (True, None, "see this chat\u2019s own folder, its squad\u2019s shared folder"),
        (True, None, "Of chief\u2019s own files,"),
        (True, None, "Other files on this computer stay open to them."),
        # With no walls around them, they are held to nothing.
        (True, "no walls", "aren\u2019t held to this"),
    ],
)
def test_the_files_note_says_what_the_terminal_sees(
    others: bool, unset: str | None, said: str
) -> None:
    permissions = {"internet": {"unset": unset}}
    settings = {"other_people": others, "permissions": permissions}
    assert said in call("terminalNote", settings)


def test_a_draft_lasts_while_it_differs_and_counts_as_the_server_saves() -> None:
    got = run_js(
        "".join(read(file) for file in FILES)
        + """
        const typed = draftOnType(null, "a!", "a\\r\\n");
        console.log(JSON.stringify({
          typed,
          back: draftOnType({text: "x", before: "a"}, "a", "a"),
          moved: draftOnType({text: "x", before: "a"}, "a", "b"),
          saved: draftAfterSave({text: "new ", before: "a"}, {text: "new "}),
          typedOn: draftAfterSave({text: "newer", before: "a"}, {text: "new "}),
          count: instructionsCount("  ab  ", typed),
          over: instructionsCount("x".repeat(8001), {before: "a"}),
          alreadyOver: instructionsCount("x".repeat(8001), {before: "y".repeat(8001)}),
        }));
        """
    )

    assert got == {
        "typed": {"text": "a!", "before": "a\r\n"},
        "back": None,
        "moved": {"text": "a", "before": "a"},
        "saved": None,
        "typedOn": {"text": "newer", "before": "new"},
        "count": "2 of 8000. Not saved",
        "over": "8001 of 8000, so it can\u2019t be saved",
        "alreadyOver": "8001 of 8000. Not saved",
    }
