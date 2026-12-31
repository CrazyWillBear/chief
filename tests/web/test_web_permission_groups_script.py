"""The Permission groups page's pure helpers (``permission_groups_pure.js``), run
under node. Skipped without node."""

import json
from typing import Any

import pytest

from chief.web.assets import read
from tests.node_js import needs_node, run_js

pytestmark = needs_node

FILES = ("buffers_pure.js", "tools_pure.js", "settings_pure.js")
MAIL = ["mcp_mail_read", "mcp_mail_send"]
PAGE: dict[str, Any] = {
    "tools": [
        *({"name": n, "server": None, "powerful": False} for n in ("reply", "finish")),
        {"name": "shell", "server": None, "powerful": True},
        {"name": "mcp_exa_search", "server": "exa", "powerful": False},
        *({"name": name, "server": "mail", "powerful": False} for name in MAIL),
    ],
    "patterns": {
        "mcp_mail_*": MAIL,
        "gone": [],
        "*": ["reply", "finish", "shell", "mcp_exa_search", *MAIL],
    },
}
Group = dict[str, list[str]]


def group(*allow: str, deny: tuple[str, ...] = ()) -> Group:
    return {"allow": [*allow], "deny": [*deny]}


def call(name: str, *args: object, page: object = PAGE) -> Any:
    given = ", ".join(json.dumps(arg) for arg in (page, *args))
    source = "".join(read(file) for file in (*FILES, "permission_groups_pure.js"))
    return run_js(f"{source}process.stdout.write(JSON.stringify({name}({given})));")


def tool(name: str) -> dict[str, Any]:
    return next(t for t in PAGE["tools"] if t["name"] == name)


@pytest.mark.parametrize(
    ("before", "name", "on", "after"),
    [
        (group(), "shell", True, group("shell")),
        (group("shell", "reply"), "shell", False, group("reply")),
        # All of a service: one tool is left out, and comes back.
        (
            group("server:mail"),
            "mcp_mail_send",
            False,
            group("server:mail", deny=("mcp_mail_send",)),
        ),
        (
            group("server:mail", deny=("mcp_mail_send",)),
            "mcp_mail_send",
            True,
            group("server:mail"),
        ),
        # A pattern written by hand stays, and the tool is left out by name.
        (
            group("mcp_mail_*"),
            "mcp_mail_read",
            False,
            group("mcp_mail_*", deny=("mcp_mail_read",)),
        ),
        # In a group of every tool, what the service gets later goes too.
        (
            group("*"),
            "mcp_mail_send",
            False,
            group("*", "mcp_mail_read", deny=("server:mail",)),
        ),
        (
            group("*", "mcp_mail_read", deny=("server:mail",)),
            "mcp_mail_send",
            True,
            group("*", *MAIL, deny=("server:mail",)),
        ),
        (
            group("*", *MAIL, deny=("server:mail",)),
            "mcp_mail_read",
            False,
            group("*", "mcp_mail_send", deny=("server:mail",)),
        ),
        (group("*"), "shell", False, group("*", deny=("shell",))),
        (group("*", deny=("shell",)), "shell", True, group("*")),
    ],
)
def test_a_tick_changes_one_tool(
    before: Group, name: str, on: bool, after: Group
) -> None:
    assert call("tick", before, tool(name), on) == after
    assert call("admitted", after, tool(name)) is on


def test_a_tool_a_pattern_leaves_out_says_which() -> None:
    kept_out = group("reply", deny=("mcp_mail_*",))
    assert call("keptOutBy", kept_out, tool("mcp_mail_read")) == "mcp_mail_*"
    by_name = group("server:mail", deny=("mcp_mail_read",))
    assert call("keptOutBy", by_name, tool("mcp_mail_read")) is None


@pytest.mark.parametrize(
    ("before", "choice", "after", "state"),
    [
        (group("reply"), "all", group("reply", "server:mail"), "all"),
        (group("server:mail"), "none", group(), "none"),
        # Some keeps what was ticked, by name.
        (group("server:mail"), "some", group(*MAIL), "some"),
        (
            group("server:mail", deny=("mcp_mail_send",)),
            "some",
            group("mcp_mail_read"),
            "some",
        ),
        (group("mcp_mail_read"), "all", group("server:mail"), "all"),
        # A pattern is never dropped: the service is left out past it.
        (
            group("mcp_mail_*"),
            "none",
            group("mcp_mail_*", deny=("server:mail",)),
            "none",
        ),
        (
            group("mcp_mail_*"),
            "some",
            group("mcp_mail_*", *MAIL, deny=("server:mail",)),
            "some",
        ),
        (group("*"), "none", group("*", deny=("server:mail",)), "none"),
        (group("*", deny=("server:mail",)), "all", group("*"), "all"),
        (
            group("*"),
            "some",
            group("*", *MAIL, deny=("server:mail",)),
            "some",
        ),
    ],
)
def test_a_service_is_none_some_or_all(
    before: Group, choice: str, after: Group, state: str
) -> None:
    assert call("setService", before, "mail", choice) == after
    assert call("serviceState", after, "mail") == state


@pytest.mark.parametrize(
    ("given", "let_in"),
    [
        (group("*"), True),
        (group("*", deny=(*MAIL,)), True),  # each by name, so not what comes later
        (group("*", deny=("server:mail",)), False),
        (group("*", "mcp_mail_read", deny=("server:mail",)), False),
        (group("server:mail"), True),
        (group("mcp_mail_read"), False),
    ],
)
def test_what_a_service_gets_later_is_let_in_or_not(given: Group, let_in: bool) -> None:
    assert call("letsInLater", given, "mail") is let_in


def test_a_service_not_connected_now_is_still_listed() -> None:
    assert call("servicesOf", group("server:cal")) == ["exa", "mail", "cal"]


def test_who_uses_a_group_names_its_chats_squads_and_subagents() -> None:
    squads = [
        {"name": "Crew", "leader": "web:lead", "members": ["web:b"]},
        {"name": "Idle", "leader": "web:z", "members": []},
    ]
    used = {
        "chats": ["web:b", "web:main", "web:lead"],
        "squads": ["Idle"],
        "agents": ["helper"],
        "default": True,
    }
    main, b, lead = (
        {"name": name, "key": key}
        for name, key in (("Main", "web:main"), ("b", "web:b"), ("lead", "web:lead"))
    )
    assert call("usersOf", used, page=squads) == [
        ["new squad members, by default"],
        [main],
        ["squad Crew (", b, ", ", lead, ")"],
        ["new members of squad Idle"],
        ["subagent helper"],
    ]


def test_what_no_box_stands_for_is_listed() -> None:
    mixed = group("*", "reply", "mcp_mail_*", "server:exa", deny=("gone",))
    assert call("handWritten", mixed) == [
        {"entry": "mcp_mail_*", "words": "Lets in"},
        {"entry": "gone", "words": "Leaves out"},
    ]


@pytest.mark.parametrize(
    ("given", "sentence"),
    [
        (group("reply", "server:exa"), "Can reply in the chat, and use all of Web"),
        (group("*"), "Can use every tool."),
        (group("*", deny=("shell",)), "Can use every tool, but not run commands."),
        (
            group("*", deny=("shell", "server:mail", "server:cal")),
            "Can use every tool, but not run commands. Leaves out Mail, and Cal.",
        ),
        (
            group("*", "mcp_mail_read", deny=("server:mail",)),
            "Can use every tool. Leaves out some of Mail.",
        ),
        (
            group("reply", "shell", "mcp_mail_read"),
            "Can run commands, reply in the chat, and use some of Mail.",
        ),
        (group("server:mail", deny=("mcp_mail_send",)), "Can use most of Mail."),
        (group("server:cal"), "Can use all of Cal."),
        (group("gone"), "Has no tool that is there now."),
        (
            group(deny=("shell",)),
            "Only for subagents: can use every tool, but not run commands.",
        ),
    ],
)
def test_a_group_reads_as_one_sentence(given: Group, sentence: str) -> None:
    assert call("groupSentence", given).startswith(sentence)


@pytest.mark.parametrize(
    ("chats", "allow", "says"),
    [("all", ["reply"], True), ("own", ["reply"], False), (None, ["reply"], False)]
    + [("all", [], True)],
)
def test_a_group_says_when_its_chats_read_every_chat(
    chats: str | None, allow: list[str], says: bool
) -> None:
    given = {**group(*allow), "permissions": {"chats": chats}}
    said = call("groupSentence", given)
    assert said.endswith(" Can read all chats\u2019 messages.") is says


def test_a_group_with_nothing_but_permissions_is_not_one_for_subagents() -> None:
    only = {**group(), "permissions": {"chats": None, "internet": "yes"}}
    assert call("groupSentence", only) == (
        "Gives permissions and no tools. "
        "Can use the internet from the terminal without asking."
    )
    # With a deny it is a subagent's again, and no chat gets what it gives.
    wide = {**group(deny=("shell",)), "permissions": {"chats": "all"}}
    assert call("groupSentence", wide) == (
        "Only for subagents: can use every tool, but not run commands."
    )


def test_a_question_and_a_refusal_name_a_chat_with_its_key() -> None:
    """Two chats can share a name, so one alone never says who gets access."""
    source = "".join(read(file) for file in (*FILES, "permission_groups_pure.js"))
    texts = [
        "Could steer:\n+1555: x, y\n+1666: x\nweb:main: x\n+1999: x",
        "Pick a group for web:x:\n+1555\n+1999\nsubagent helper",
        "Pick at least one tool.",
        "These get it:\nChat +1555\nChat +1999\nNew members of squad crew",
    ]
    said = run_js(
        f"""{source}
        learnNames([{{thread: "+1555", name: "Ana: work"}},
          {{thread: "+1666", name: "Ana: work"}}]);
        process.stdout.write(JSON.stringify({json.dumps(texts)}.map(withNames)));"""
    )
    assert said == [
        "Could steer:\n+1555 (Ana work): x, y\n+1666 (Ana work): x\n"
        "web:main (Main): x\n+1999: x",
        "Pick a group for web:x:\n+1555 (Ana work)\n+1999\nsubagent helper",
        "Pick at least one tool.",
        "These get it:\nChat +1555 (Ana work)\nChat +1999\nNew members of squad crew",
    ]


@pytest.mark.parametrize(
    ("name", "shown"),
    [
        ("Group: Mum", "chat1 (Group: Mum)"),
        ("Group: Mum (+1555): web search", "chat1 (Group: Mum +1555 web search)"),
        ("Group: Mum\uff08+1555\uff09\uff1a x", "chat1 (Group: Mum +1555 x)"),
        ("Group: x): y, +1555 [z", "chat1 (Group: x y, +1555 z)"),
        ("SMS: Bank: x", "chat1 (SMS: Bank x)"),
        ("():", "chat1"),
    ],
)
def test_a_name_its_people_chose_cannot_look_like_another_entry(
    name: str, shown: str
) -> None:
    source = "".join(read(file) for file in (*FILES, "permission_groups_pure.js"))
    said = run_js(
        f"""{source}
        learnNames([{{thread: "chat1", name: {json.dumps(name)}}}]);
        process.stdout.write(JSON.stringify(withNames("Q:\\nchat1: terminal")));"""
    )
    assert said == f"Q:\n{shown}: terminal"


def test_a_long_group_counts_what_it_does_not_name() -> None:
    names = ("read_file", "load_skill", "finish", "text_owner", "reply", "shell")
    tools = [{"name": n, "server": None, "powerful": n == "shell"} for n in names]
    page = {"tools": tools, "patterns": {}}
    said = call("groupSentence", group(*names), page=page)
    assert said == (
        "Can run commands, read files, load a skill, finish and report back, "
        "and use 2 more tools."
    )


OPT_IN: dict[str, Any] = {
    **PAGE,
    "tools": [{**t, "opt_in": t["server"] == "mail"} for t in PAGE["tools"]],
}


@pytest.mark.parametrize(
    ("given", "state"),
    [
        (group("*"), "none"),
        (group("mcp_*"), "none"),
        (group("*", "server:mail"), "all"),
        (group("mcp_mail_*"), "some"),
        (group("*", "mcp_mail_read"), "some"),
        (group("server:mail", deny=("mcp_*",)), "all"),
    ],
)
def test_an_opt_in_service_is_on_only_where_the_group_names_it(
    given: Group, state: str
) -> None:
    page = {**OPT_IN, "patterns": {**OPT_IN["patterns"], "mcp_*": MAIL}}
    assert call("serviceState", given, "mail", page=page) == state


@pytest.mark.parametrize(
    ("given", "let_in"),
    [
        (group("*"), False),
        (group("*", "mcp_*"), False),
        (group("*", "mcp_mail_read"), False),
        (group("*", "mcp_mail_*"), True),
        (group("*", "server:mail"), True),
        (group("*", "server:mail", deny=("server:mail",)), False),
    ],
)
def test_every_tool_never_lets_in_what_an_opt_in_service_gets_later(
    given: Group, let_in: bool
) -> None:
    assert call("letsInLater", given, "mail", page=OPT_IN) is let_in


def test_an_opt_in_service_is_put_on_in_a_group_of_every_tool() -> None:
    on = group("*", "server:mail")
    assert call("setService", group("*"), "mail", "all", page=OPT_IN) == on
    read = next(t for t in OPT_IN["tools"] if t["name"] == "mcp_mail_read")
    one = group("*", "mcp_mail_read")
    assert call("tick", group("*"), read, True, page=OPT_IN) == one
    said = call("groupSentence", group("*"), page=OPT_IN)
    assert said == "Can use every tool. Leaves out Mail."


def test_a_group_says_each_permission_it_gives() -> None:
    wide = {"chats": "all", "internet": "yes", "files": "any"}
    said = call("groupSentence", {**group("reply"), "permissions": wide})
    assert said == (
        "Can reply in the chat. Can read all chats\u2019 messages. "
        "Can use the internet from the terminal without asking. Can reach any file."
    )
    narrow = {"chats": "own", "internet": "no", "files": "own"}
    said = call("groupSentence", {**group("reply"), "permissions": narrow})
    assert said == "Can reply in the chat."


@pytest.mark.parametrize(
    ("was", "on", "after"),
    [
        (None, True, "yes"),
        (None, False, None),
        ("yes", False, None),
        ("no", False, "no"),  # written by hand, and it stays as it was
        ("no", True, "yes"),
    ],
)
def test_a_switch_gives_a_permission_or_leaves_what_was_there(
    was: str | None, on: bool, after: str | None
) -> None:
    source = "".join(read(file) for file in (*FILES, "permission_groups_pure.js"))
    now = {"chats": "all", "internet": None if on else "yes"}
    said = run_js(
        f"""{source}
        const net = GIVES.find((give) => give.name === "internet");
        process.stdout.write(JSON.stringify(switched({json.dumps(now)},
          {json.dumps({"internet": was})}, net, {json.dumps(on)})));"""
    )
    assert said == {"chats": "all", "internet": after}
