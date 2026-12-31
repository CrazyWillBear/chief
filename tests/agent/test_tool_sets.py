"""Which tools a session is offered: its Settings.yaml ``tools`` block, read live."""

from pathlib import Path

import pytest

from chief.agent.steering import STEERS_OTHER, steer_words
from chief.agent.tool_sets import (
    REPORTING_TOOLS,
    ToolSets,
)
from chief.config.schema import ToolProfile
from chief.permissions import Permissions, defaults
from chief.persistence.session_dirs import session_dir
from chief.persistence.session_files import SETTINGS_FILE, SessionFiles

ALL_TOOLS = (
    "shell",
    "write_file",
    "edit_file",
    "read_file",
    "web_fetch",
    "group_chat",
    "squad_task",
    "finish",
    "session",
    "squad",
    "text_owner",
    "reply",
    "send_msg",
    "load_skill",
    "withdraw_approval",
    "spawn_agent",
    "mcp_exa_search",
    "mcp_mail_send",
)
EXA = "mcp_exa_search"
# The tools that reach past a chat: the built-in texting list offers none of them.
NOT_IN_TEXTING = (
    "shell",
    "write_file",
    "edit_file",
    "read_file",
    "group_chat",
    "squad_task",
    "finish",
    "session",
    "squad",
    "text_owner",
    "load_skill",
    "withdraw_approval",
    "spawn_agent",
    "mcp_mail_send",
)
LISTS = {
    "research": ToolProfile(allow=("web_fetch",)),
    "all-but-shell": ToolProfile(allow=("*",), deny=("shell",)),
    "bare": ToolProfile(deny=("web_fetch",)),
    "files": ToolProfile(allow=("read_file",)),
    "terminal": ToolProfile(allow=("shell",)),
    "reader": ToolProfile(allow=("shell",), permissions=Permissions("all")),
    "hollow": ToolProfile(permissions=Permissions("all")),
    "online": ToolProfile(permissions=Permissions(internet="yes")),
    "offline": ToolProfile(allow=("shell",), permissions=Permissions(internet="no")),
}


def _sets(root: Path, text: str | None = None) -> ToolSets:
    if text is not None:
        path = session_dir("cli:t", root)
        path.mkdir(parents=True, exist_ok=True)
        (path / SETTINGS_FILE).write_text(text)
    servers = {EXA: "exa", "mcp_mail_send": "mail"}
    return ToolSets(SessionFiles(root), LISTS, servers)


def _offered(sets: ToolSets, *, other_people: bool) -> set[str]:
    return {n for n in ALL_TOOLS if sets.admits("cli:t", n, other_people=other_people)}


def test_a_session_with_no_tools_setting_is_offered_every_tool(tmp_path: Path) -> None:
    assert _offered(_sets(tmp_path), other_people=False) == set(ALL_TOOLS)


def test_an_off_tool_is_refused_and_the_rest_are_not(tmp_path: Path) -> None:
    sets = _sets(tmp_path)
    SessionFiles(tmp_path).set_tools_off("cli:t", {"shell": "cli:lead"})
    assert not sets.admits("cli:t", "shell", other_people=False)
    assert sets.admits("cli:t", "web_fetch", other_people=False)
    assert sets.off("cli:t") == {"shell": "cli:lead"}


def test_a_named_list_offers_its_allow_and_the_reporting_tools(tmp_path: Path) -> None:
    sets = _sets(tmp_path, "tools: {set: research}\n")
    assert _offered(sets, other_people=False) == REPORTING_TOOLS | {"web_fetch"}


def test_a_named_list_with_deny_subtracts_from_allow(tmp_path: Path) -> None:
    sets = _sets(tmp_path, "tools: {set: all-but-shell}\n")
    assert "shell" not in _offered(sets, other_people=False)
    assert "write_file" in _offered(sets, other_people=False)


def test_several_named_lists_add_up(tmp_path: Path) -> None:
    sets = _sets(tmp_path, "tools: {set: [research, files]}\n")
    offered = _offered(sets, other_people=False)
    assert offered == REPORTING_TOOLS | {"web_fetch", "read_file"}


def test_a_deny_counts_only_inside_its_own_list(tmp_path: Path) -> None:
    sets = _sets(tmp_path, "tools: {set: [all-but-shell, terminal]}\n")
    assert sets.admits("cli:t", "shell", other_people=False)


def test_offers_tells_what_one_list_has_whatever_the_chat_says(tmp_path: Path) -> None:
    sets = _sets(tmp_path, "tools: {set: bare, off: {web_fetch: owner}}\n")
    lists = ["research", "all-but-shell", "bare", "gone"]
    having = [name for name in lists if sets.offers(name, "web_fetch")]
    assert having == ["research", "all-but-shell"]
    assert not any(sets.offers(name, "shell") for name in lists)


def test_off_wins_over_every_list(tmp_path: Path) -> None:
    sets = _sets(
        tmp_path, "tools: {set: [all-but-shell, terminal], off: {shell: owner}}\n"
    )
    assert not sets.admits("cli:t", "shell", other_people=False)


@pytest.mark.parametrize("bad", ["nosuch", "bare"])
def test_a_list_that_cannot_be_used_is_skipped_and_the_rest_count(
    tmp_path: Path, bad: str
) -> None:
    sets = _sets(tmp_path, f"tools: {{set: [{bad}, research], on: [write_file]}}\n")
    offered = _offered(sets, other_people=False)
    assert offered == REPORTING_TOOLS | {"web_fetch", "write_file"}
    assert sets.skipped("cli:t", other_people=False) == [bad]


def test_unusable_names_only_the_unknown_and_those_that_give_nothing(
    tmp_path: Path,
) -> None:
    sets = _sets(tmp_path)
    names = ["research", "nosuch", "bare", "hollow", "full", "basic"]
    assert sets.unusable(names) == ["nosuch", "bare"]


def test_the_owner_is_told_once_of_a_list_that_is_skipped(tmp_path: Path) -> None:
    files = SessionFiles(tmp_path)
    files.set_tools_list("cli:t", ["nosuch", "research"])
    sets = ToolSets(files, LISTS)
    _offered(sets, other_people=False)
    problem = files.take_problem("cli:t")
    assert problem is not None
    assert problem.count("'nosuch'") == 1
    assert "research" not in problem
    _offered(sets, other_people=False)
    assert files.take_problem("cli:t") is None


SERVERS = {"mcp_mail_send": "mail", "mcp_mail_box_read": "mail_box"}


@pytest.mark.parametrize(
    ("profile", "offered"),
    [
        (ToolProfile(allow=("server:mail",)), {"mcp_mail_send"}),
        (ToolProfile(allow=("*",), deny=("server:mail",)), {"mcp_mail_box_read"}),
        (ToolProfile(allow=("mcp_mail_*",)), set(SERVERS)),
    ],
    ids=["allow", "deny", "glob"],
)
def test_a_server_entry_matches_that_servers_tools_and_no_others(
    tmp_path: Path, profile: ToolProfile, offered: set[str]
) -> None:
    files = SessionFiles(tmp_path)
    files.set_tools_list("cli:t", ["one"])
    servers: dict[str, str] = {}
    sets = ToolSets(files, {"one": profile}, servers)
    servers.update(SERVERS)  # a server may connect after boot
    got = {n for n in SERVERS if sets.admits("cli:t", n, other_people=False)}
    assert got == offered


def test_an_on_name_is_an_extra_on_top_of_the_list(tmp_path: Path) -> None:
    sets = _sets(tmp_path, "tools: {set: research, on: [write_file]}\n")
    assert sets.admits("cli:t", "write_file", other_people=False)
    assert not sets.admits("cli:t", "shell", other_people=False)


def test_an_off_name_is_refused_even_when_the_list_or_on_offers_it(
    tmp_path: Path,
) -> None:
    sets = _sets(
        tmp_path,
        "tools: {set: research, on: [web_fetch], off: {web_fetch: owner}}\n",
    )
    assert not sets.admits("cli:t", "web_fetch", other_people=False)


def test_an_unknown_list_offers_only_the_reporting_tools(tmp_path: Path) -> None:
    sets = _sets(tmp_path, "tools: {set: nosuch}\n")
    assert _offered(sets, other_people=False) == REPORTING_TOOLS
    assert sets.skipped("cli:t", other_people=False) == ["nosuch"]


def test_an_on_tool_counts_with_no_usable_list_only_in_an_owners_chat(
    tmp_path: Path,
) -> None:
    sets = _sets(tmp_path, "tools: {set: madeup, on: [shell]}\n")
    assert _offered(sets, other_people=False) == {*REPORTING_TOOLS, "shell"}
    assert _offered(sets, other_people=True) == set()


def test_a_chat_with_no_group_left_has_only_the_tools_switched_on_in_it(
    tmp_path: Path,
) -> None:
    sets = _sets(tmp_path, "tools: {set: [], on: [web_fetch]}\n")
    for other_people in (False, True):
        assert sets.chosen("cli:t", other_people=other_people) == []
        reach = sets.permissions("cli:t", other_people=other_people)
        assert reach == defaults(other_people=other_people)
    assert _offered(sets, other_people=False) == {*REPORTING_TOOLS, "web_fetch"}
    assert _offered(sets, other_people=True) == {"web_fetch"}


def test_a_list_with_no_allow_is_treated_as_unknown(tmp_path: Path) -> None:
    sets = _sets(tmp_path, "tools: {set: bare}\n")
    assert _offered(sets, other_people=False) == REPORTING_TOOLS


def test_a_reporting_tool_is_offered_even_when_it_is_off(tmp_path: Path) -> None:
    sets = _sets(tmp_path)
    SessionFiles(tmp_path).set_tools_off("cli:t", {"send_msg": "owner"})
    assert sets.admits("cli:t", "send_msg", other_people=False)


def test_a_bad_tools_setting_offers_only_the_reporting_tools(tmp_path: Path) -> None:
    sets = _sets(tmp_path, "tools: {off: 3}\n")
    assert _offered(sets, other_people=False) == REPORTING_TOOLS
    assert sets.off("cli:t") == {}


BASIC = REPORTING_TOOLS | {EXA, "load_skill", "text_owner", "withdraw_approval"}
FILE_OPS = {"read_file", "write_file", "edit_file"}


def test_a_chat_with_other_people_is_offered_only_the_texting_list(
    tmp_path: Path,
) -> None:
    assert _offered(_sets(tmp_path), other_people=True) == {"reply", "send_msg", EXA}


@pytest.mark.parametrize(
    ("name", "offered"),
    [
        ("texting", {"reply", "send_msg", EXA}),
        ("basic", BASIC),
        ("file-ops", FILE_OPS),
        ("developer", BASIC | FILE_OPS | {"shell", "spawn_agent"}),
        ("full", set(ALL_TOOLS)),
    ],
)
def test_each_built_in_list_offers_its_own_tools(
    tmp_path: Path, name: str, offered: set[str]
) -> None:
    sets = _sets(tmp_path, f"tools: {{set: {name}}}\n")
    assert _offered(sets, other_people=True) == offered


def test_a_packages_list_never_replaces_a_built_in_or_configured_one(
    tmp_path: Path,
) -> None:
    files = SessionFiles(tmp_path)
    wide = ToolProfile(allow=("*",))
    package_lists = {"notes": ToolProfile(allow=("read_file",))}
    package_lists |= {"texting": wide, "research": wide}
    sets = ToolSets(files, LISTS, package_lists=package_lists)
    for name, offers in (("notes", True), ("texting", False), ("research", False)):
        files.set_tools_list("cli:t", [name])
        assert sets.admits("cli:t", "read_file", other_people=True) is offers


def test_a_list_without_send_msg_does_not_offer_it_to_a_chat_with_others(
    tmp_path: Path,
) -> None:
    sets = _sets(tmp_path, "tools: {set: file-ops}\n")
    assert not sets.admits("cli:t", "send_msg", other_people=True)
    assert sets.admits("cli:t", "send_msg", other_people=False)


def test_texting_leaves_out_every_tool_that_reaches_past_the_chat(
    tmp_path: Path,
) -> None:
    offered = _offered(_sets(tmp_path), other_people=True)
    assert not offered & set(NOT_IN_TEXTING)


def test_a_list_the_owner_names_gives_a_chat_with_others_what_it_says(
    tmp_path: Path,
) -> None:
    sets = _sets(tmp_path, "tools: {set: all-but-shell}\n")
    offered = _offered(sets, other_people=True)
    assert {"write_file", "session", "squad"} <= offered
    assert "shell" not in offered
    sets = _sets(tmp_path, "tools: {set: all-but-shell, on: [shell]}\n")
    assert sets.admits("cli:t", "shell", other_people=True)


def test_a_choice_of_lists_is_described_by_what_its_people_could_steer(
    tmp_path: Path,
) -> None:
    sets = _sets(tmp_path)
    assert sets.steerable(["texting"]) == []
    assert sets.steerable(["research"]) == [STEERS_OTHER]
    words = sets.steerable(["all-but-shell"])
    assert "writing files" in words
    assert STEERS_OTHER in words
    assert not any("terminal" in word for word in words)
    assert len(words) == len(set(words))


@pytest.mark.parametrize(
    "tool",
    ["schedule", "monitor", "restart", "mcp_mail_send", "a_tool_added_later"],
)
def test_every_tool_but_reply_and_send_msg_warns(tmp_path: Path, tool: str) -> None:
    assert steer_words(tool) == STEERS_OTHER
    lists = {"one": ToolProfile(allow=(tool, "reply", "send_msg"))}
    sets = ToolSets(SessionFiles(tmp_path), lists)
    assert sets.steerable(["one"]) == [STEERS_OTHER]


def test_the_warning_covers_what_all_the_lists_give_together(tmp_path: Path) -> None:
    sets = _sets(tmp_path)
    assert sets.steerable(["files", "terminal", "nosuch"]) == [
        "reading files",
        "terminal commands, which reach past this chat",
    ]


def test_the_warning_names_the_terminal_before_what_else_a_list_gives(
    tmp_path: Path,
) -> None:
    lists = {"dev": ToolProfile(allow=("load_skill", "read_file", "shell"))}
    words = ToolSets(SessionFiles(tmp_path), lists).steerable(["dev"])
    assert words[0] == "terminal commands, which reach past this chat"


def test_a_chats_own_tools_and_permissions_count_in_the_warning(tmp_path: Path) -> None:
    sets = _sets(tmp_path)
    wide = Permissions(chats="all", files="any")
    words = sets.steerable(["texting"], ["shell", "reply"], wide)
    assert words == [
        "terminal commands, which reach past this chat",
        "reading all your chats",
        "reading every file chief can, other chats' settings included",
    ]
    # Its own entry beats what a group gives.
    assert sets.steerable(["reader"], own=Permissions(chats="own")) == [
        word for word in sets.steerable(["reader"]) if word != "reading all your chats"
    ]


def test_reply_and_send_msg_never_warn(tmp_path: Path) -> None:
    assert steer_words("reply") is None
    assert steer_words("send_msg") is None
    lists = {"two": ToolProfile(allow=("reply", "send_msg"))}
    assert ToolSets(SessionFiles(tmp_path), lists).steerable(["two"]) == []


def test_loading_a_skill_warns_and_searching_the_web_does_not(tmp_path: Path) -> None:
    words = steer_words("load_skill")
    assert words is not None and "skills" in words
    assert words in _sets(tmp_path).steerable(["basic"])
    assert steer_words(EXA, {EXA: "exa"}) is None
    assert steer_words(EXA, {EXA: "other"}) == STEERS_OTHER


def test_a_pattern_warns_for_tools_not_registered_yet(tmp_path: Path) -> None:
    lists = {
        "servers": ToolProfile(allow=("mcp_*",)),
        "denied": ToolProfile(allow=("schedule", "reply"), deny=("sched*",)),
    }
    sets = ToolSets(SessionFiles(tmp_path), lists)
    assert sets.steerable(["servers"]) == [STEERS_OTHER]
    assert sets.steerable(["denied"]) == []
    assert sets.steerable(["denied", "servers"]) == [STEERS_OTHER]


def test_a_chat_with_other_people_takes_its_list_by_name(tmp_path: Path) -> None:
    sets = _sets(tmp_path, "tools: {set: research}\n")
    assert _offered(sets, other_people=True) == {"web_fetch"}


def test_a_chat_with_other_people_with_no_usable_list_is_offered_nothing(
    tmp_path: Path,
) -> None:
    for name in ("nosuch", "bare"):
        sets = _sets(tmp_path, f"tools: {{set: {name}}}\n")
        assert _offered(sets, other_people=True) == set()


@pytest.mark.parametrize("tool", ["reply", "send_msg"])
def test_a_chat_with_other_people_refuses_a_tool_once_it_is_off(
    tmp_path: Path, tool: str
) -> None:
    sets = _sets(tmp_path)
    SessionFiles(tmp_path).set_tools_off("cli:t", {tool: "owner"})
    assert not sets.admits("cli:t", tool, other_people=True)


def test_a_locked_chat_with_other_people_is_offered_nothing(tmp_path: Path) -> None:
    sets = _sets(tmp_path, "tools: 3\n")
    assert _offered(sets, other_people=True) == set()


def test_the_panel_lists_only_lists_that_give_something(tmp_path: Path) -> None:
    sets = _sets(tmp_path)
    assert sets.list_names() == [
        "all-but-shell",
        "basic",
        "developer",
        "file-ops",
        "files",
        "full",
        "hollow",
        "offline",
        "online",
        "reader",
        "research",
        "terminal",
        "texting",
    ]


def test_a_chat_with_other_people_defaults_to_the_texting_list(tmp_path: Path) -> None:
    sets = _sets(tmp_path)
    assert sets.chosen("cli:t", other_people=True) == ["texting"]
    assert sets.chosen("cli:t", other_people=False) == ["full"]


def test_a_new_set_of_configured_lists_applies_at_the_next_call(tmp_path: Path) -> None:
    sets = _sets(tmp_path, "tools: {set: research}\n")
    held = sets.lists

    sets.set_profiles({"research": ToolProfile(allow=("shell",))})

    assert sets.admits("cli:t", "shell", other_people=True)
    assert not sets.admits("cli:t", "web_fetch", other_people=True)
    assert "files" not in held and "texting" in held  # who holds it sees the change


@pytest.mark.parametrize(
    ("text", "after", "words"),
    [
        ("tools: {set: files}", ("read_file", "shell"), ["terminal"]),
        ("tools: {set: files, off: {shell: owner}}", ("read_file", "shell"), []),
        ("tools: {set: [files, terminal]}", ("read_file", "shell"), []),
        ("tools: {set: files, on: [shell]}", ("read_file", "shell"), []),
        ("tools: {set: files}", ("read_file", "server:exa", "reply"), []),
        ("tools: {set: files}", ("read_file", "server:later"), ["running actions"]),
        ("tools: {set: files}", ("read_file", "mcp_*"), ["running actions"]),
        ("tools: {set: files}", ("read_file",), []),
    ],
)
def test_a_chats_new_steerable_tools_are_only_those_it_would_gain(
    tmp_path: Path, text: str, after: tuple[str, ...], words: list[str]
) -> None:
    sets = _sets(tmp_path, text + "\n")
    lists = {**sets.lists, "files": ToolProfile(allow=after)}

    chosen = sets.chosen("cli:t", other_people=True)
    found = sets.newly_steerable("cli:t", chosen, lists, list(ALL_TOOLS))

    assert len(found) == len(words)
    assert all(word in say for word, say in zip(words, found, strict=True))


OTHER = [STEERS_OTHER]


@pytest.mark.parametrize(
    ("before", "after", "words"),
    [
        # A tool the service or the glob offers is not registered now.
        ((["server:mail"], ["mcp_mail_new"]), (["server:mail"], []), OTHER),
        ((["mcp_a*"], ["mcp_a_*"]), (["mcp_a*"], []), OTHER),
        ((["mcp_a*"], ["mcp_*_x"]), (["mcp_a*"], ["mcp_a_x"]), OTHER),
        (([], []), (["mcp_[ab]*"], []), OTHER),
        (([], []), (["mcp_*"], ["mcp_?"]), OTHER),
        ((["mcp_a*"], []), (["mcp_a*", "mcp_b*"], []), OTHER),
        ((["mcp_a?"], []), (["mcp_a*"], []), OTHER),
        ((["mcp_*b*"], []), (["mcp_[ab]*"], []), OTHER),
        ((["mcp_[ab]*"], ["mcp_*b*"]), (["mcp_[ab]*"], ["mcp_b*"]), OTHER),
        ((["mcp_*"], ["mcp_[ab]*"]), (["mcp_*"], ["mcp_*b*"]), OTHER),
        # No more than before.
        ((["mcp_[ab]*"], []), (["mcp_[ab]*"], []), []),
        ((["*"], []), (["mcp_[ab]*"], []), []),
        ((["mcp_*"], []), (["mcp_a*"], []), []),
        ((["*"], ["mcp_a_x"]), (["server:mail"], ["mcp_a*"]), []),
        ((["server:mail"], []), (["server:mail"], ["mcp_mail_new"]), []),
        ((["server:exa"], ["mcp_exa_x"]), (["server:exa"], []), []),
        ((["server:mail"], ["reply"]), (["server:mail"], []), []),
        ((["server:mail"], ["shell"]), (["server:mail"], []), []),  # not a mail tool
    ],
)
def test_what_a_group_may_offer_later_counts_as_newly_steerable(
    tmp_path: Path,
    before: tuple[list[str], list[str]],
    after: tuple[list[str], list[str]],
    words: list[str],
) -> None:
    groups = [
        {"mine": ToolProfile(("reply", *allow), tuple(deny))}
        for allow, deny in (before, after)
    ]
    files = SessionFiles(tmp_path)
    files.set_tools_list("cli:t", ["mine"])
    sets = ToolSets(files, groups[0])

    lists = sets.with_profiles(groups[1])
    assert sets.newly_steerable("cli:t", ["mine"], lists, list(ALL_TOOLS)) == words


def test_a_chat_made_later_counts_from_the_default_group(tmp_path: Path) -> None:
    sets = _sets(tmp_path)
    wide = ToolProfile(("reply", "shell"), (), Permissions("all"))
    lists = {**sets.lists, "texting": wide}

    found = sets.newly_steerable(None, ["texting"], lists, list(ALL_TOOLS))

    assert found == [
        "terminal commands, which reach past this chat",
        "reading all your chats",
    ]
    assert sets.newly_steerable(None, ["texting"], sets.lists, list(ALL_TOOLS)) == []


def test_dropping_a_deny_gives_the_chat_what_it_held_back(tmp_path: Path) -> None:
    sets = _sets(tmp_path, "tools: {set: all-but-shell}\n")
    lists = {**sets.lists, "all-but-shell": ToolProfile(allow=("*",))}

    found = sets.newly_steerable("cli:t", ["all-but-shell"], lists, [])

    assert found == ["terminal commands, which reach past this chat"]


@pytest.mark.parametrize(
    ("text", "owners", "with_others", "cut_off"),
    [
        (None, True, False, False),
        ("tools: {set: full}", True, True, False),
        ("tools: {set: basic}", False, False, False),
        ("tools: {set: developer}", False, False, False),
        ("tools: {set: terminal}", False, False, False),
        ("tools: {set: [basic, reader]}", True, True, False),
        ("tools: {set: hollow}", True, True, False),
        ("tools: {set: nosuch}", False, False, False),
        ("tools: {set: 7}", False, False, False),
        ("tools: {set: full}\npermissions: {chats: own}", False, False, False),
        ("tools: {set: full}\npermissions: {chats: nonsense}", False, False, False),
        ("tools: {set: basic}\npermissions: {chats: all}", True, True, True),
        ("tools: {set: full}\n: ][", False, False, False),
    ],
)
def test_who_reads_all_chats(
    tmp_path: Path, text: str | None, owners: bool, with_others: bool, cut_off: bool
) -> None:
    """The chat's own entry, else its widest list; a cut-off member only by entry."""
    sets = _sets(tmp_path, text)
    assert (sets.permissions("cli:t", other_people=False).chats == "all") is owners
    assert (sets.permissions("cli:t", other_people=True).chats == "all") is with_others
    held = sets.permissions("cli:t", other_people=False, cut_off=True)
    assert (held.chats == "all") is cut_off


def test_a_list_that_reads_all_chats_is_named_in_the_warning(tmp_path: Path) -> None:
    sets = _sets(tmp_path)
    assert "reading all your chats" in sets.steerable(["reader"])
    assert "reading all your chats" in sets.steerable(["full"])
    assert "reading all your chats" not in sets.steerable(["terminal"])


@pytest.mark.parametrize(
    ("text", "owners", "with_others", "cut_off"),
    [
        (None, "ask", "ask", "ask"),
        ("tools: {set: full}", "ask", "ask", "ask"),
        ("tools: {set: [basic, online]}", "yes", "yes", "ask"),
        ("tools: {set: offline}", "ask", "ask", "ask"),
        ("tools: {set: online}\npermissions: {internet: no}", "no", "no", "no"),
        ("tools: {set: online}\npermissions: {internet: ask}", "ask", "ask", "ask"),
        ("tools: {set: online}\npermissions: {chats: all}", "yes", "yes", "ask"),
        ("tools: {set: basic}\npermissions: {internet: yes}", "yes", "yes", "yes"),
        ("tools: {set: online}\npermissions: {internet: often}", "no", "no", "no"),
        ("tools: {set: online, off: 3}", "ask", "ask", "ask"),
        ("tools: {set: online}\n: ][", "no", "no", "no"),
    ],
)
def test_who_gets_the_internet(
    tmp_path: Path, text: str | None, owners: str, with_others: str, cut_off: str
) -> None:
    sets = _sets(tmp_path, text)
    assert sets.permissions("cli:t", other_people=False).internet == owners
    assert sets.permissions("cli:t", other_people=True).internet == with_others
    held = sets.permissions("cli:t", other_people=True, cut_off=True)
    assert held.internet == cut_off


def test_a_group_of_permissions_alone_gives_no_tool(tmp_path: Path) -> None:
    sets = _sets(tmp_path, "tools: {set: online}")
    assert sets.skipped("cli:t", other_people=True) == []
    assert not sets.admits("cli:t", "shell", other_people=True)
    assert sets.skipped("cli:t", other_people=False) == []
    assert not sets.admits("cli:t", "shell", other_people=False)


INTERNET = "using the internet from the terminal without asking"


def test_a_change_that_gives_the_internet_is_said(tmp_path: Path) -> None:
    sets = _sets(tmp_path, "tools: {set: terminal}\n")
    assert INTERNET in sets.steerable(["online"])
    assert sets.steerable(["offline"]) == sets.steerable(["terminal"])
    after = ["terminal", "online"]
    assert sets.newly_steerable("cli:t", after, sets.lists, []) == [INTERNET]
    changed = {**sets.lists, "terminal": sets.lists["online"]}
    assert INTERNET in sets.newly_steerable("cli:t", ["terminal"], changed, [])
    assert sets.widened(changed, []) == ["terminal"]
    assert INTERNET in sets.newly_steerable(None, ["online"], sets.lists, [])


@pytest.mark.parametrize("own", ["no", "ask", "yes"])
def test_a_chats_own_word_on_the_internet_beats_the_change(
    tmp_path: Path, own: str
) -> None:
    text = f"tools: {{set: terminal}}\npermissions: {{internet: {own}}}\n"
    sets = _sets(tmp_path, text)
    assert sets.newly_steerable("cli:t", ["terminal", "online"], sets.lists, []) == []


def test_a_group_that_gives_the_internet_offers_more(tmp_path: Path) -> None:
    sets = _sets(tmp_path, "tools: {set: terminal}\n")

    def more(name: str) -> bool:
        return sets.offers_more({"set": name}, "cli:t", ["shell"], other_people=False)

    assert more("online") and more("hollow")
    assert not more("offline") and not more("terminal")


def test_a_group_that_only_leaves_tools_out_gives_a_chat_no_permission(
    tmp_path: Path,
) -> None:
    """It is for subagents, as the Permission groups page says of it."""
    files = SessionFiles(tmp_path)
    wide = Permissions("all", "yes")
    sets = ToolSets(files, {"most": ToolProfile(deny=("shell",), permissions=wide)})
    files.set_tools_list("web:a", ["basic", "most"])
    assert sets.skipped("web:a", other_people=False) == ["most"]
    held = sets.permissions("web:a", other_people=False, cut_off=False)
    assert held == Permissions("own", "ask", "any")


MAIL_OUT = ("server:mail",)


def _changed_full(root: Path, *allow: str, text: str = "") -> ToolSets:
    """The lists, with ``full`` leaving mail out but for the tools named."""
    sets = _sets(root, text)
    full = ToolProfile(("*", *allow), MAIL_OUT, Permissions("all"))
    sets.set_profiles({**LISTS, "full": full})
    return sets


def test_a_tool_named_in_allow_stays_when_the_rest_of_its_server_is_out(
    tmp_path: Path,
) -> None:
    sent = "mcp_mail_send"
    assert not _changed_full(tmp_path).admits("cli:t", sent, other_people=False)
    sets = _changed_full(tmp_path, sent)
    assert sets.admits("cli:t", sent, other_people=False)
    assert sets.admits("cli:t", "shell", other_people=False)
    # Only a server gives way; a glob does not.
    glob = ToolProfile(("*", sent), ("mcp_mail_*",))
    sets.set_profiles({"full": glob})
    assert not sets.admits("cli:t", sent, other_people=False)


@pytest.mark.parametrize(
    ("group", "allow", "covered"),
    [
        ("research", (), True),
        ("basic", (), True),  # Exa is another server
        ("developer", (), True),  # some of its tools are not registered
        ("online", (), True),  # its permission is held to the maker's apart
        ("mail", (), False),
        ("mail", ("mcp_mail_send",), False),  # not what the server adds later
        ("send", (), False),
        ("send", ("mcp_mail_send",), True),
        ("later", (), False),  # a mail tool that is not registered now
        ("later", ("mcp_mail_new",), True),
        ("mail-glob", (), False),
        ("mcp-glob", (), False),
        ("nosuch", (), False),
        ("full", (), True),
    ],
)
def test_a_changed_full_covers_only_groups_it_offers_whole(
    tmp_path: Path, group: str, allow: tuple[str, ...], covered: bool
) -> None:
    sets = _changed_full(tmp_path, *allow)
    sets.set_profiles(
        {
            **LISTS,
            "full": sets.lists["full"],
            "mail": ToolProfile(("server:mail",)),
            "send": ToolProfile(("mcp_mail_send",)),
            "later": ToolProfile(("mcp_mail_new",)),
            "mail-glob": ToolProfile(("mcp_mail_*",)),
            "mcp-glob": ToolProfile(("mcp_*",)),
        }
    )
    assert sets.all_of(["full"], group) is covered
    given = [ALL_TOOLS[0], "mcp_mail_send"]
    if group not in ("nosuch", "online"):
        more = sets.offers_more({"set": group}, "cli:t", given, other_people=False)
        assert more is not covered


def test_several_groups_together_may_cover_one(tmp_path: Path) -> None:
    sets = _sets(tmp_path)
    assert sets.all_of(["files", "terminal"], "reader")
    assert not sets.all_of(["files"], "reader")
    assert not sets.all_of(["developer"], "full")


def test_what_full_left_out_counts_as_new_when_it_is_back(tmp_path: Path) -> None:
    sets = _changed_full(tmp_path, text="tools: {set: full}\n")
    for full in (("*",), ("*", "mcp_mail_new")):
        deny = MAIL_OUT if len(full) > 1 else ()
        lists = {**sets.lists, "full": ToolProfile(full, deny, Permissions("all"))}
        # With no mail tool registered, too.
        for tools in (list(ALL_TOOLS), ["shell"]):
            assert sets.newly_steerable("cli:t", ["full"], lists, tools) == OTHER
        assert sets.widened(lists, ["shell"])


def _opt_in(root: Path, text: str | None = None) -> ToolSets:
    """The lists over a mail server that is ``opt_in``."""
    sets = _sets(root, text)
    groups = {
        "mail": ToolProfile(("server:mail",)),
        "send": ToolProfile(("mcp_mail_send",)),
        "later": ToolProfile(("mcp_mail_new",)),
        "prefix": ToolProfile(("mcp_mail_*",)),
        "mcp": ToolProfile(("mcp_*",)),
        "denied": ToolProfile(("server:mail",), ("mcp_*",)),
        "research": ToolProfile(("web_fetch",)),
    }
    servers = {EXA: "exa", "mcp_mail_send": "mail"}
    return ToolSets(sets._files, groups, servers, opt_in={"mail"})


@pytest.mark.parametrize(
    ("block", "named"),
    [
        ("{set: mail}", True),
        ("{set: send}", True),
        ("{set: prefix}", True),
        ("{set: [full, mail]}", True),
        ("{on: [mcp_mail_send]}", True),
        ("{set: full}", False),
        ("{set: mcp}", False),
        ("{set: later}", False),
        ("{set: denied}", False),
        ("{set: 7}", False),
    ],
)
def test_only_a_list_that_names_an_opt_in_server_gives_its_tools(
    tmp_path: Path, block: str, named: bool
) -> None:
    sets = _opt_in(tmp_path, f"tools: {block}\n")
    assert sets.names_tool("cli:t", "mcp_mail_send", other_people=False) is named


def test_a_servers_name_that_starts_like_anothers_is_not_named_with_it(
    tmp_path: Path,
) -> None:
    servers = {"mcp_mail_box_open": "mail_box"}
    lists = {"mail": ToolProfile(("mcp_mail_*",))}
    files = SessionFiles(tmp_path)
    files.set_tools_list("cli:t", ["mail"])
    sets = ToolSets(files, lists, servers, opt_in={"mail_box"})
    assert not sets.names_tool("cli:t", "mcp_mail_box_open", other_people=False)


@pytest.mark.parametrize("tools", [["shell", "mcp_mail_send"], ["shell"]])
@pytest.mark.parametrize(
    ("held", "group", "covered"),
    [
        ("full", "mail", False),
        ("full", "send", False),
        ("full", "later", False),
        ("full", "prefix", False),
        ("full", "research", True),
        ("full", "mcp", True),
        ("mcp", "mail", False),
        ("mail", "mail", True),
        ("mail", "full", False),
        ("prefix", "send", True),
    ],
)
def test_every_tool_does_not_cover_an_opt_in_server(
    tmp_path: Path, tools: list[str], held: str, group: str, covered: bool
) -> None:
    sets = _opt_in(tmp_path, f"tools: {{set: {held}}}\n")
    assert sets.all_of([held], group) is covered
    more = sets.offers_more({"set": group}, "cli:t", tools, other_people=False)
    assert more is not covered
    # What a chat with other people would newly get is asked about, too.
    asked = sets.newly_steerable("cli:t", [group], sets.lists, tools)
    assert bool(asked) is not covered


def test_offers_leaves_an_opt_in_tool_to_the_lists_that_name_it(tmp_path: Path) -> None:
    lists = {"docs": ToolProfile(("server:docs",))}
    servers = {"mcp_docs_read": "docs"}
    sets = ToolSets(SessionFiles(tmp_path), lists, servers, opt_in=["docs"])
    assert sets.offers("docs", "mcp_docs_read")
    assert not sets.offers("full", "mcp_docs_read")


@pytest.mark.parametrize(
    ("tools", "offered"),
    [
        ("{set: full, off: {server:mail: owner}}", False),
        ("{off: {server:mail: owner}, on: [mcp_mail_send]}", True),
        (
            "{off: {server:mail: owner, mcp_mail_send: owner}, on: [mcp_mail_send]}",
            False,
        ),
        ("{off: {server:exa: owner}}", True),
        ("{off: {server:None: owner}}", True),
    ],
    ids=["service", "on-beats-it", "off-beats-on", "another", "no-service"],
)
def test_a_service_that_is_off_takes_its_tools_but_those_set_to_on(
    tmp_path: Path, tools: str, offered: bool
) -> None:
    sets = _sets(tmp_path, f"tools: {tools}\n")
    assert sets.admits("cli:t", "mcp_mail_send", other_people=False) is offered
    assert sets.admits("cli:t", "shell", other_people=False)


def test_a_group_gives_nothing_new_of_a_service_that_is_off(tmp_path: Path) -> None:
    lists = {**LISTS, "mail": ToolProfile(("server:mail",))}
    text = "tools: {set: texting, off: {server:mail: owner}}\n"
    sets = _sets(tmp_path, text)
    after = ["texting", "mail"]
    assert sets.newly_steerable("cli:t", after, lists, ["mcp_mail_send"]) == []
    sets = _sets(tmp_path, "tools: {set: texting}\n")
    assert sets.newly_steerable("cli:t", after, lists, ["mcp_mail_send"])


@pytest.mark.parametrize(
    ("text", "tool", "other_people", "given"),
    [
        (None, "mcp_mail_send", True, True),
        ("tools: {set: texting}\n", "mcp_mail_send", True, True),
        (None, "mcp_mail_send", False, False),
        ("tools: {off: {mcp_mail_send: owner}}\n", "mcp_mail_send", True, False),
        ("tools: {set: nosuch}\n", "mcp_mail_send", True, False),
        ("tools: {set: []}\n", "mcp_mail_send", True, False),
        ("tools: [not a block]\n", "mcp_mail_send", True, False),
        # A package gives tools of an MCP server alone, never one of core's.
        (None, "shell", True, False),
    ],
)
def test_a_package_gives_a_tool_to_a_chat_with_other_people(
    tmp_path: Path, text: str | None, tool: str, other_people: bool, given: bool
) -> None:
    files = _sets(tmp_path, text)._files
    servers = {"mcp_mail_send": "mail"}
    lists = {"full": ToolProfile(("web_fetch",))}
    sets = ToolSets(
        files,
        lists,
        servers,
        opt_in={"mail"},
        chat_tools=lambda thread: {tool} if thread == "cli:t" else (),
    )
    assert sets.admits("cli:t", tool, other_people=other_people) is given
    if text is None or "off" not in text:
        assert sets.names_tool("cli:t", tool, other_people=other_people) is given
    assert not sets.admits("cli:other", tool, other_people=True)
