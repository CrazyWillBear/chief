"""Comparing permission groups while a server they name is not connected.

Chief can't tell then which server a tool is from, so the answer must hold for what
the tools turn out to be once they register.
"""

import random
from pathlib import Path

import pytest

from chief.agent.tool_sets import ToolSets
from chief.config.schema import ToolProfile
from chief.persistence.session_files import SessionFiles

MAIL_OUT = ToolProfile(("*",), ("server:mail",))
SEND = "mcp_mail_send"
SENDER = ToolProfile((SEND,))


@pytest.mark.parametrize("connected", [True, False])
@pytest.mark.parametrize(
    "held",
    [
        [MAIL_OUT],
        [MAIL_OUT, ToolProfile(("*",), (SEND,))],
        [ToolProfile(("mcp_[mc]*",), ("server:mail",))],
        [ToolProfile(("mcp_????_*",), ("server:mail",))],
    ],
    ids=["one", "two", "set", "marks"],
)
def test_a_tool_of_a_server_left_out_is_new_before_it_connects_too(
    tmp_path: Path, held: list[ToolProfile], connected: bool
) -> None:
    lists = {**{f"g{at}": group for at, group in enumerate(held)}, "sender": SENDER}
    names = [name for name in lists if name != "sender"]
    files = SessionFiles(tmp_path)
    files.set_tools_list("web:a", names)
    sets = ToolSets(files, lists, {SEND: "mail"} if connected else {})
    tools = [SEND] if connected else ["shell"]

    assert not sets.all_of(names, "sender")
    for block in ({"set": "sender"}, {"set": names, "on": [SEND]}):
        assert sets.offers_more(block, "web:a", tools, other_people=False)
    after = [*names, "sender"]
    assert sets.newly_steerable("web:a", after, sets.lists, tools)


def test_the_same_groups_give_nothing_new_before_a_server_connects(
    tmp_path: Path,
) -> None:
    files = SessionFiles(tmp_path)
    files.set_tools_list("web:a", ["most"])
    sets = ToolSets(files, {"most": MAIL_OUT, "sender": SENDER})
    assert not sets.offers_more({"set": "most"}, "web:a", ["shell"], other_people=False)
    assert not sets.newly_steerable("web:a", ["most"], sets.lists, ["shell"])


READS = ToolProfile(("mcp_mail_*",), (SEND,))


@pytest.mark.parametrize("connected", [True, False])
@pytest.mark.parametrize(
    ("held", "opt_in", "tool"),
    [
        # Every tool does not give an opt_in server's, connected or not.
        ([ToolProfile(("*",)), READS], ["mail"], SEND),
        # Mail's pattern does not name the other server, whichever is looked at first.
        ([ToolProfile(("mcp_mail_*",))], ["mail", "mail_box"], "mcp_mail_box_open"),
        ([ToolProfile(("mcp_mail_*",))], ["mail_box", "mail"], "mcp_mail_box_open"),
    ],
    ids=["read-only", "overlap", "other-order"],
)
def test_an_opt_in_tool_is_covered_only_by_a_group_that_names_its_server(
    tmp_path: Path,
    held: list[ToolProfile],
    opt_in: list[str],
    tool: str,
    connected: bool,
) -> None:
    lists = {f"g{at}": group for at, group in enumerate(held)}
    others = {"one": ToolProfile((tool,)), "box": ToolProfile(("mcp_mail_box_*",))}
    servers = {SEND: "mail", "mcp_mail_box_open": "mail_box"} if connected else {}
    sets = ToolSets(SessionFiles(tmp_path), {**lists, **others}, servers, opt_in=opt_in)
    assert not sets.all_of([*lists], "one")
    assert "mail_box" not in opt_in or not sets.all_of([*lists], "box")


TOOLS = {
    f"mcp_{server}_{tool}": server
    for server in ("mail", "cal", "mail_box")
    for tool in ("a", "ab", "b")
}
ENTRIES = (
    *(
        "*",
        "mcp_*",
        "mcp_mail_*",
        "mcp_mail_a*",
        "mcp_[mc]*",
        "mcp_???_*",
        "*_a",
        "sh*",
    ),
    *("server:mail", "server:cal", "server:mail_box", "shell", "mcp_mail_a"),
    *("mcp_mail_b", "mcp_cal_a", "mcp_mail_box_a", "mcp_mail_box_ab"),
)


@pytest.mark.parametrize("opt_in", [(), ("mail",), ("mail", "mail_box")])
def test_what_groups_cover_they_still_cover_once_every_tool_is_there(
    tmp_path: Path, opt_in: tuple[str, ...]
) -> None:
    """Random groups: "covered" is never wrong, whichever tools are there already."""
    rng = random.Random(608)
    files = SessionFiles(tmp_path)

    def group() -> ToolProfile:
        allow = rng.sample(ENTRIES, rng.randint(1, 3))
        rest = [entry for entry in ENTRIES if entry not in allow]
        return ToolProfile(tuple(allow), tuple(rng.sample(rest, rng.randint(0, 3))))

    covered = 0
    for _ in range(6000):
        lists = {"a": group(), "b": group(), "other": group()}
        there = {name: TOOLS[name] for name in rng.sample([*TOOLS], rng.randint(0, 3))}
        if not ToolSets(files, lists, there, opt_in=opt_in).all_of(["a", "b"], "other"):
            continue
        covered += 1
        later = ToolSets(files, lists, TOOLS, opt_in=opt_in)
        for name in (*TOOLS, "shell", "shut"):
            if later._gives_tool(lists["other"], name, TOOLS):
                held = (later._gives_tool(lists[g], name, TOOLS) for g in ("a", "b"))
                assert any(held), (lists, there, name)
    assert covered > 300  # it did say "covered" often enough to mean something


@pytest.mark.parametrize("connected", [True, False])
@pytest.mark.parametrize(
    ("shown", "asks"), [("[mcp_mail_*]", True), ("[mcp_mail_read]", False)]
)
def test_an_opt_in_tool_the_chat_was_shown_counts_as_given_to_it(
    tmp_path: Path, shown: str, asks: bool, connected: bool
) -> None:
    """Taking ``deny`` away gives it to the chat's people, though no group names it."""
    files = SessionFiles(tmp_path)
    path = files.settings_path("+1555")
    path.parent.mkdir(parents=True)
    path.write_text(f"tools: {{set: most}}\nmcp: {{shown: {shown}}}\n")
    lists = {"most": ToolProfile(("*",), (SEND,))}
    servers = {SEND: "mail"} if connected else {}
    sets = ToolSets(files, lists, servers, opt_in={"mail"})
    after = {**sets.lists, "most": ToolProfile(("*",))}
    tools = ["shell", *servers]
    if connected or asks:  # else a tool of another server may be called that
        assert bool(sets.newly_steerable("+1555", ["most"], after, tools)) is asks
    assert not sets.newly_steerable("+1555", ["most"], sets.lists, tools)


def test_a_group_counts_as_widened_for_a_chat_that_may_have_been_shown_a_tool(
    tmp_path: Path,
) -> None:
    lists = {"most": ToolProfile(("*",), (SEND,))}
    sets = ToolSets(SessionFiles(tmp_path), lists, {SEND: "mail"}, opt_in={"mail"})
    after = {**sets.lists, "most": ToolProfile(("*",))}
    assert sets.widened(after, [SEND]) == ["most"]
    assert sets.widened(sets.lists, [SEND]) == []


def test_a_group_counts_as_widened_for_a_chat_that_was_not_shown_the_tool(
    tmp_path: Path,
) -> None:
    lists = {"most": ToolProfile(("*",))}
    sets = ToolSets(SessionFiles(tmp_path), lists, {SEND: "mail"}, opt_in={"mail"})
    after = {**sets.lists, "most": ToolProfile(("*", SEND))}
    assert sets.widened(after, [SEND]) == ["most"]
