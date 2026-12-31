"""The rules behind the Permission groups page: order, saves, moves and warnings."""

from collections.abc import Mapping
from pathlib import Path
from typing import Any

import pytest

from chief.agent.tool_sets import ToolSets
from chief.config import load_config, load_raw
from chief.config.schema import ToolProfile
from chief.persistence.session_files import SessionFiles
from chief.subagents import AgentRegistry
from chief.web.permission_groups import (
    GroupError,
    PermissionGroups,
    ordered,
    starting_place,
)

TOOLS = [
    *("read_file", "write_file", "edit_file", "shell", "spawn_agent"),
    *("reply", "send_msg", "session", "load_skill", "mcp_exa_search", "mcp_mail_send"),
]
SERVERS = {"mcp_exa_search": "exa", "mcp_mail_send": "mail"}
CONFIG = """\
# mine
tool_profiles:
  notes: {allow: [read_file, "mcp_x_*"], color: teal}
  terminal:
    allow: [shell]

# the port
web_port: 9000
"""
BUILT_IN = ["full", "developer", "file-ops", "basic", "texting"]


class Page:
    """The rules over real files in ``root``."""

    def __init__(self, root: Path, config: str = CONFIG) -> None:
        self.config = root / "config.yaml"
        self.config.write_text(config)
        self.files = SessionFiles(root / "sessions")
        self.agents_dir = root / "agents"
        self.agents_dir.mkdir()
        packages = {"memory": ToolProfile(allow=("read_file", "load_skill"))}
        profiles = load_config(self.config).tool_profiles
        self.sets = ToolSets(self.files, profiles, SERVERS, packages)
        agents = AgentRegistry(self.agents_dir)
        self.groups = PermissionGroups(
            self.sets, self.files, agents, lambda: TOOLS, SERVERS, self.config
        )

    def names(self) -> list[str]:
        return [group["name"] for group in self.groups.read({})["groups"]]

    def group(self, name: str, chats: Mapping[str, bool] | None = None) -> Any:
        found = self.groups.read(chats or {})["groups"]
        return next(group for group in found if group["name"] == name)

    def save(self, name: str, was: str = "", **changes: Any) -> str | None:
        now = self.group(was) if was else {"allow": [], "deny": [], "color": "ink"}
        body = {key: now[key] for key in ("allow", "deny", "color")}
        before = {key: now[key] for key in ("allow", "deny")} if was else None
        others = changes.pop("others", [])
        agreed = changes.pop("agreed", False)
        return self.groups.save(
            name,
            was=was,
            before=changes.pop("before", before),
            **{**body, **changes},
            others=others,
            agreed=agreed,
        )

    def agent(self, name: str, group: str) -> Path:
        path = self.agents_dir / f"{name}.md"
        path.write_text(f"---\nname: {name}\ntool_profile: {group}\n---\nhi\n")
        return path

    def profiles(self) -> Any:
        return load_raw(self.config)["tool_profiles"]


@pytest.fixture
def page(tmp_path: Path) -> Page:
    return Page(tmp_path)


def test_a_new_group_starts_above_the_first_with_less_power() -> None:
    weights = {"top": (5, 9), "mid": (2, 6), "low": (2, 3), "end": (0, 4)}
    order = list(weights)
    assert starting_place(order, weights, (3, 1)) == 1
    assert starting_place(order, weights, (2, 5)) == 2
    assert starting_place(order, weights, (2, 6)) == 2  # a tie goes below
    assert starting_place(order, weights, (0, 4)) == 4
    assert starting_place(["end", "top"], weights, (1, 0)) == 0  # the owner's order


WEIGHTS = {
    **{"full": (9, 20), "developer": (4, 11), "file-ops": (2, 3)},
    **{"memory": (0, 2), "basic": (0, 6), "texting": (0, 3), "mine": (3, 3)},
}


@pytest.mark.parametrize(
    ("saved", "expected"),
    [
        (None, "full developer mine file-ops memory basic texting"),
        ({"a": 1}, "full developer mine file-ops memory basic texting"),
        (["gone", 3, "basic", "basic"], "full developer mine file-ops memory basic "),
        (["texting", "mine", "full"], "developer file-ops memory basic texting mine"),
    ],
)
def test_groups_the_saved_order_leaves_out_get_their_starting_place(
    saved: object, expected: str
) -> None:
    order = ordered(saved, list(WEIGHTS), WEIGHTS)
    assert " ".join(order).startswith(expected)
    assert sorted(order) == sorted(WEIGHTS)


def test_the_page_lists_every_group_from_most_to_least(page: Page) -> None:
    names = page.names()
    assert [name for name in names if name not in ("notes", "terminal")] == [
        *("full", "developer", "file-ops", "memory", "basic", "texting"),
    ]
    assert names.index("terminal") < names.index("memory")
    assert set(page.names()) == {*BUILT_IN, "memory", "notes", "terminal"}
    assert page.group("notes")["color"] == "teal"
    assert page.group("terminal")["color"] == "ink"
    assert not page.group("full")["editable"]
    assert page.group("basic")["shipped"] and not page.group("notes")["shipped"]


def test_the_page_names_who_uses_a_group(page: Page) -> None:
    page.files.set_tools_list("web:a", ["notes", "basic"])
    page.agent("helper", "notes")
    chats = {"web:a": False, "web:b": False, "+1555": True}

    notes = page.group("notes", chats)
    assert (notes["chats"], notes["agents"]) == (["web:a"], ["helper"])
    assert notes["stranded"] == ["subagent helper"]  # web:a has basic too
    assert page.group("full", chats)["chats"] == ["web:b"]
    assert page.group("texting", chats)["chats"] == ["+1555"]


def test_the_page_gets_what_each_hand_written_pattern_admits(tmp_path: Path) -> None:
    config = "tool_profiles: {a: {allow: [read_file, 'mcp_m*', gone, 'server:exa']}}\n"
    patterns = Page(tmp_path, config).groups.read({})["patterns"]
    assert patterns["mcp_m*"] == ["mcp_mail_send"]
    assert patterns["gone"] == []
    assert "read_file" not in patterns and "server:exa" not in patterns


def test_a_saved_group_applies_at_once_and_keeps_the_rest_of_the_file(
    page: Page,
) -> None:
    page.files.set_tools_list("web:a", ["mine"])
    before = page.names()

    allow = ["read_file", "server:mail"]
    assert page.save(" my  own ", allow=allow, color="gold") is None

    assert page.profiles()["my own"] == {"allow": allow, "color": "gold"}
    assert page.sets.lists["my own"] == ToolProfile(allow=tuple(allow))
    assert [name for name in page.names() if name != "my own"] == before
    text = page.config.read_text()
    assert "# mine" in text and "\n# the port\nweb_port: 9000" in text


def test_the_place_said_before_saving_is_where_a_new_group_lands(page: Page) -> None:
    for name, allow in (("a", ["shell", "write_file", "session"]), ("b", ["reply"])):
        above = page.groups.place(allow, [])
        page.save(name, allow=allow)
        names = page.names()
        after = names[names.index(name) + 1 :]
        assert above == (after[0] if after else None)
    assert page.names()[-1] == "b"


def test_editing_a_group_never_moves_it(page: Page) -> None:
    before = page.names()
    page.save("notes", was="notes", allow=["shell", "session", "write_file"])
    assert page.names() == before
    page.save("diary", was="notes")
    assert page.names() == ["diary" if name == "notes" else name for name in before]


def test_a_built_in_group_can_be_changed_but_not_renamed_or_deleted(
    page: Page,
) -> None:
    page.save("basic", was="basic", allow=["load_skill"])
    assert page.sets.lists["basic"].allow == ("load_skill",)
    for name in ("basic", "memory"):
        with pytest.raises(GroupError, match="can't be renamed"):
            page.save("other", was=name)
        with pytest.raises(GroupError, match="can't be deleted"):
            page.groups.delete(name, None, others=[], agreed=False)
    with pytest.raises(GroupError, match="full"):
        page.save("full", was="full", color="teal")


@pytest.mark.parametrize(
    ("name", "changes", "match"),
    [
        ("Notes", {}, "already a group named notes"),
        ("readonly", {}, "already"),
        ("FULL", {}, "already"),
        ("  ", {}, "name"),
        ("x" * 41, {}, "40"),
        ("a\u202eb", {}, "characters"),
        ("ok", {"allow": []}, "at least one tool"),
        ("ok", {"allow": [], "deny": ["shell"]}, "at least one tool"),
        ("ok", {"color": "pink"}, "color"),
        ("ok", {"allow": ["shell"], "deny": ["shell"]}, "both allow and deny"),
        ("ok", {"allow": ["*"], "deny": ["send_msg"]}, "send_msg"),
    ],
)
def test_what_cannot_be_saved_says_what_is_wrong(
    page: Page, name: str, changes: dict[str, Any], match: str
) -> None:
    before = page.config.read_text()
    with pytest.raises(GroupError, match=match):
        page.save(name, **{"allow": ["shell"], **changes})
    assert page.config.read_text() == before


def test_a_group_changed_in_the_file_meanwhile_is_not_overwritten(page: Page) -> None:
    seen = {"allow": ["read_file"], "deny": []}  # the pattern was added since
    with pytest.raises(GroupError, match="changed"):
        page.save("notes", was="notes", before=seen, allow=["shell"])
    with pytest.raises(GroupError, match="no group named gone"):
        page.groups.save(
            "gone",
            was="gone",
            before=seen,
            allow=["shell"],
            deny=[],
            color="ink",
            others=[],
            agreed=False,
        )


def test_a_group_only_for_subagents_can_change_its_color(tmp_path: Path) -> None:
    page = Page(tmp_path, "tool_profiles: {safe: {deny: [shell]}}\n")
    page.save("safe", was="safe", color="rust")
    assert page.profiles()["safe"] == {"deny": ["shell"], "color": "rust"}
    page.save("safe", was="safe", color="ink")
    assert page.profiles()["safe"] == {"deny": ["shell"]}


BROKEN = """\
tool_profiles:
  notes: {allow: [read_file]}
  odd: {allow: shell}
"""


def test_a_broken_entry_shows_why_blocks_saves_and_can_be_deleted(page: Page) -> None:
    page.config.write_text(BROKEN)

    assert "must be a list" in page.group("odd")["problem"]
    assert page.group("notes")["problem"] is None
    with pytest.raises(GroupError, match=r"tool_profiles\.odd"):
        page.save("new", allow=["shell"])
    page.groups.delete("odd", None, others=[], agreed=False)
    assert "odd" not in page.names()
    page.save("new", allow=["shell"])


def test_a_broken_entry_over_a_built_in_can_be_deleted(page: Page) -> None:
    page.config.write_text("tool_profiles: {basic: {allow: 1}}\n")
    assert page.group("basic")["problem"]
    page.groups.delete("basic", None, others=[], agreed=False)
    assert page.group("basic")["problem"] is None


def test_a_file_that_cannot_be_read_says_so_and_shows_what_runs(page: Page) -> None:
    page.config.write_text("a: [\n")
    body = page.groups.read({})
    assert "config.yaml" in body["notices"][0]
    assert "notes" in page.names()
    with pytest.raises(GroupError, match="can't be read"):
        page.save("new", allow=["shell"])


def test_a_hand_edit_not_running_yet_is_said_and_applies_with_a_save(
    page: Page,
) -> None:
    assert page.groups.read({})["notices"] == []
    page.config.write_text(CONFIG.replace("[shell]", "[shell, reply]"))
    assert "next save" in page.groups.read({})["notices"][0]
    page.save("new", allow=["read_file"])
    assert page.sets.lists["terminal"].allow == ("shell", "reply")
    assert page.groups.read({})["notices"] == []


def test_a_rename_moves_every_chat_and_agent(page: Page) -> None:
    page.files.set_tools_list("web:one", ["notes"])
    page.files.set_tools_list("web:two", ["basic", "notes"])
    path = page.agent("helper", "notes")

    page.save("diary", was="notes")

    assert page.files.naming("diary") == {
        "web:one": ["diary"],
        "web:two": ["basic", "diary"],
    }
    assert 'tool_profile: "diary"' in path.read_text()
    assert "notes" not in page.sets.lists and "diary" in page.sets.lists
    assert page.profiles()["diary"] == {
        "allow": ["read_file", "mcp_x_*"],
        "color": "teal",
    }
    assert "notes" not in page.profiles()


def test_a_name_may_change_only_its_case(page: Page) -> None:
    page.save("Notes", was="notes")
    assert "Notes" in page.names() and "notes" not in page.names()


def _stuck(page: Page) -> tuple[dict[str, list[str]], str]:
    """Two chats on ``notes``, and an agent file that can't be rewritten."""
    page.files.set_tools_list("web:one", ["notes"])
    page.files.set_tools_list("web:two", ["basic", "notes"])
    page.agent("a", "notes")
    path = page.agent("z", "notes")
    path.write_text("---\nname: z\ntool_profile: >-\n  notes\n---\nhi\n")
    return page.files.naming("notes"), page.config.read_text()


@pytest.mark.parametrize("how", ["rename", "delete"])
def test_a_move_that_fails_part_way_leaves_everything_as_it_was(
    page: Page, how: str
) -> None:
    chats, config = _stuck(page)
    names, lists = page.names(), dict(page.sets.lists)

    with pytest.raises(GroupError, match=r"z\.md"):
        if how == "rename":
            page.save("diary", was="notes")
        else:
            page.groups.delete("notes", "basic", others=[], agreed=False)

    assert page.files.naming("notes") == chats
    assert 'tool_profile: "notes"' in (page.agents_dir / "a.md").read_text()
    assert dict(page.sets.lists) == lists
    assert page.names() == names
    assert page.profiles() == {
        "notes": {"allow": ["read_file", "mcp_x_*"], "color": "teal"},
        "terminal": {"allow": ["shell"]},
    }
    assert "web_port: 9000" in config


def test_deleting_asks_for_a_replacement_only_where_it_is_the_only_group(
    page: Page,
) -> None:
    page.files.set_tools_list("web:two", ["basic", "notes"])
    page.groups.delete("notes", None, others=[], agreed=False)
    assert page.files.naming("basic") == {"web:two": ["basic"]}

    page.files.set_tools_list("web:one", ["terminal"])
    page.files.set_tools_list("web:two", ["basic", "terminal"])
    with pytest.raises(GroupError, match="web:one"):
        page.groups.delete("terminal", None, others=[], agreed=False)
    for bad in ("terminal", "nosuch"):
        with pytest.raises(GroupError, match="another group"):
            page.groups.delete("terminal", bad, others=[], agreed=False)
    page.groups.delete("terminal", "file-ops", others=[], agreed=False)
    assert page.files.naming("file-ops") == {"web:one": ["file-ops"]}
    assert page.files.naming("basic") == {"web:two": ["basic"]}
    assert "tool_profiles" not in load_raw(page.config)


def test_an_agent_never_loses_its_group_without_a_replacement(page: Page) -> None:
    page.files.set_tools_list("web:odd", ["notes", "gone"])
    with pytest.raises(GroupError, match="web:odd"):  # gone is no group
        page.groups.delete("notes", None, others=[], agreed=False)
    path = page.agent("helper", "notes")
    with pytest.raises(GroupError, match="helper"):
        page.groups.delete("notes", None, others=[], agreed=False)
    page.groups.delete("notes", "basic", others=[], agreed=False)
    assert 'tool_profile: "basic"' in path.read_text()


def test_giving_other_people_a_powerful_tool_asks_first_and_names_the_chat(
    page: Page,
) -> None:
    page.files.set_tools_list("+1555", ["notes"])
    config = page.config.read_text()
    change = {"allow": ["read_file", "mcp_x_*", "shell"], "others": ["+1555", "+1999"]}

    question = page.save("notes", was="notes", **change)

    assert question is not None
    assert "+1555" in question and "terminal commands" in question
    assert "+1999" not in question  # on texting, which does not change
    assert page.config.read_text() == config
    assert page.save("notes", was="notes", **change, agreed=True) is None
    assert page.save("notes", was="notes", others=["+1555"]) is None  # nothing new


def test_a_replacement_that_gives_other_people_more_asks_too(page: Page) -> None:
    page.files.set_tools_list("+1555", ["notes"])
    question = page.groups.delete("notes", "terminal", others=["+1555"], agreed=False)
    assert question is not None and "+1555" in question
    assert "notes" in page.names()
    page.groups.delete("notes", "terminal", others=["+1555"], agreed=True)
    assert page.files.naming("terminal") == {"+1555": ["terminal"]}


def test_a_new_order_is_saved_and_keeps_names_not_known_now(page: Page) -> None:
    page.config.write_text(CONFIG + "tool_list_order: [full, gone, basic]\n")
    order = page.names()
    order.insert(0, order.pop())

    page.groups.reorder(order)

    assert page.names() == order
    saved = load_raw(page.config)["tool_list_order"]
    assert saved[saved.index("full") + 1] == "gone"
    with pytest.raises(GroupError, match="changed"):
        page.groups.reorder(order[1:])


def test_a_built_in_group_coming_back_with_more_power_asks_first(
    tmp_path: Path,
) -> None:
    page = Page(tmp_path, "tool_profiles: {developer: {allow: [reply]}}\n")
    page.files.set_tools_list("+1555", ["developer"])
    page.config.write_text("tool_profiles: {developer: {allow: 1}}\n")

    question = page.groups.delete("developer", None, others=["+1555"], agreed=False)

    assert question is not None
    assert "+1555" in question and "terminal commands" in question
    assert page.group("developer")["problem"]
    assert page.sets.lists["developer"].allow == ("reply",)
    page.groups.delete("developer", None, others=["+1555"], agreed=True)
    assert "shell" in page.sets.lists["developer"].allow


def test_a_group_that_shares_its_tools_in_the_file_is_not_changed(
    tmp_path: Path,
) -> None:
    config = "tool_profiles:\n  a: {allow: &c [reply]}\n  b: {allow: *c}\n"
    page = Page(tmp_path, config)
    page.files.set_tools_list("+1555", ["b"])

    with pytest.raises(GroupError, match="b.*anchor"):
        page.save("a", was="a", allow=["reply", "shell"], others=["+1555"])

    assert page.config.read_text() == config
    assert page.sets.lists["b"].allow == ("reply",)
