"""The rules behind the Permission groups page: order, saves, moves and warnings."""

from collections.abc import Mapping
from pathlib import Path
from typing import Any

import pytest

from chief.agent.steering import PERMISSION_WORDS
from chief.agent.tool_sets import ToolSets
from chief.config import edit_tool_profiles, load_config, load_raw
from chief.config.schema import ToolProfile
from chief.permissions import Permissions
from chief.persistence.session_files import SessionFiles
from chief.subagents import AgentRegistry
from chief.web import permission_groups
from chief.web.group_moves import SquadsFirstError
from chief.web.group_order import ordered, starting_place
from chief.web.permission_groups import GroupError, PermissionGroups
from tests.fakes import FakeProvider, text_turn
from tests.subagents.test_subagent_instructions import RESEARCHER, make_pool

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
PERMISSIONS_ONLY = """\
tool_profiles:
  notes: {allow: [read_file]}
  online: {permissions: {internet: yes}}
  safe: {deny: [shell]}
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
        self.sets = ToolSets(self.files, profiles, SERVERS, packages, {"mail"})
        agents = AgentRegistry(self.agents_dir)
        self.pool = make_pool(root, FakeProvider([text_turn("done")]), lambda: "")
        self.groups = PermissionGroups(
            *(self.sets, self.files, agents, self.pool),
            *(lambda: TOOLS, SERVERS, self.config),
        )

    def default(self) -> tuple[list[str] | None, tuple[str, ...]]:
        """The default for new squad members: in the file, and as chief runs it."""
        return load_raw(self.config).get("new_member_groups"), self.sets.new_members

    def agree_default(self, names: list[str]) -> None:
        """Save the default for new squad members, saying yes to what is asked."""
        if asked := self.groups.set_new_members(names):
            assert self.groups.set_new_members(names, agreed=asked) is None

    def names(self) -> list[str]:
        return [group["name"] for group in self.groups.read({})["groups"]]

    def group(self, name: str, chats: Mapping[str, bool] | None = None) -> Any:
        found = self.groups.read(chats or {})["groups"]
        return next(group for group in found if group["name"] == name)

    def save(self, name: str, was: str = "", **changes: Any) -> str | None:
        now = self.group(was) if was else {"allow": [], "deny": [], "color": "ink"}
        body = {key: now[key] for key in ("allow", "deny", "color")}
        shown = ("allow", "deny", "permissions")
        before = {key: now[key] for key in shown} if was else None
        others = changes.pop("others", [])
        agreed = changes.pop("agreed", "")
        squads = changes.pop("squads", {})
        return self.groups.save(
            name,
            was=was,
            before=changes.pop("before", before),
            **{**body, **changes},
            others=others,
            agreed=agreed,
            squads=squads,
        )

    def agent(self, name: str, group: str) -> Path:
        return self._agent(name, f"tool_profile: {group}")

    def agent_with(self, name: str, *groups: str) -> Path:
        return self._agent(name, f"permission_groups: [{', '.join(groups)}]")

    def _agent(self, name: str, line: str) -> Path:
        path = self.agents_dir / f"{name}.md"
        path.write_text(f"---\nname: {name}\n{line}\n---\nhi\n")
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
    assert page.group("full")["editable"]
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
    for name in ("developer", "memory"):
        with pytest.raises(GroupError, match="can't be renamed"):
            page.save("other", was=name)
        with pytest.raises(GroupError, match="can't be deleted"):
            page.groups.delete(name, None, others=[], agreed="")


def test_full_can_be_changed_and_put_back(page: Page) -> None:
    chats = Permissions(chats="all")
    assert page.save("full", was="full", deny=["server:mail"], color="teal") is None
    assert page.sets.lists["full"] == ToolProfile(("*",), ("server:mail",), chats)
    # A chief started on this file has the same group.
    assert load_config(page.config).tool_profiles["full"] == page.sets.lists["full"]
    shown = page.group("full")
    assert shown["changed"] and shown["shipped"] and shown["editable"]
    with pytest.raises(GroupError, match="at least one"):
        page.save("full", was="full", allow=[])
    with pytest.raises(GroupError, match="can't be renamed"):
        page.save("most", was="full")

    assert page.groups.delete("full", None, others=[], agreed="") is None
    assert page.sets.lists["full"] == ToolProfile(("*",), (), chats)
    assert "full" not in page.profiles() and not page.group("full")["changed"]
    with pytest.raises(GroupError, match="can't be deleted"):
        page.groups.delete("full", None, others=[], agreed="")


def test_putting_full_back_asks_where_other_peoples_chats_have_it(page: Page) -> None:
    page.save("full", was="full", deny=["server:mail"])
    page.files.set_tools_list("+1555", ["full"])
    asked = page.groups.delete("full", None, others=["+1555"], agreed="")
    assert asked is not None and "+1555" in asked
    assert page.sets.lists["full"].deny == ("server:mail",)
    assert page.groups.delete("full", None, others=["+1555"], agreed=asked) is None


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
    seen = {
        "allow": ["read_file"],
        "deny": [],
        "permissions": {"chats": None, "internet": None},
    }
    # The pattern was added since.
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
            agreed="",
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
    page.groups.delete("odd", None, others=[], agreed="")
    assert "odd" not in page.names()
    page.save("new", allow=["shell"])


def test_a_broken_entry_over_a_built_in_can_be_deleted(page: Page) -> None:
    page.config.write_text("tool_profiles: {basic: {allow: 1}}\n")
    assert page.group("basic")["problem"]
    page.groups.delete("basic", None, others=[], agreed="")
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


def _stuck(page: Page) -> dict[str, list[str]]:
    """Two chats on ``notes``, and an agent file that can't be rewritten."""
    page.files.set_tools_list("web:one", ["notes"])
    page.files.set_tools_list("web:two", ["basic", "notes"])
    page.agent("a", "notes")
    path = page.agent("z", "notes")
    path.write_text("---\nname: z\ntool_profile: &g notes\nmodel: *g\n---\nhi\n")
    return page.files.naming("notes")


@pytest.mark.parametrize("how", ["rename", "delete"])
def test_a_move_that_fails_part_way_leaves_everything_as_it_was(
    page: Page, how: str
) -> None:
    chats = _stuck(page)
    names, lists = page.names(), dict(page.sets.lists)

    with pytest.raises(GroupError, match=r"z\.md"):
        if how == "rename":
            page.save("diary", was="notes")
        else:
            page.groups.delete("notes", "basic", others=[], agreed="")

    assert page.files.naming("notes") == chats
    assert 'tool_profile: "notes"' in (page.agents_dir / "a.md").read_text()
    assert dict(page.sets.lists) == lists
    assert page.names() == names
    assert page.profiles() == {
        "notes": {"allow": ["read_file", "mcp_x_*"], "color": "teal"},
        "terminal": {"allow": ["shell"]},
    }
    text = page.config.read_text()
    assert text.startswith("# mine\n") and "\n# the port\nweb_port: 9000\n" in text


def test_deleting_asks_for_a_replacement_only_where_it_is_the_only_group(
    page: Page,
) -> None:
    page.files.set_tools_list("web:two", ["basic", "notes"])
    page.groups.delete("notes", None, others=[], agreed="")
    assert page.files.naming("basic") == {"web:two": ["basic"]}

    page.files.set_tools_list("web:one", ["terminal"])
    page.files.set_tools_list("web:two", ["basic", "terminal"])
    with pytest.raises(GroupError, match=r"take its place:\nweb:one$"):
        page.groups.delete("terminal", None, others=[], agreed="")
    for bad in ("terminal", "nosuch"):
        with pytest.raises(GroupError, match="another group"):
            page.groups.delete("terminal", bad, others=[], agreed="")
    page.groups.delete("terminal", "file-ops", others=[], agreed="")
    assert page.files.naming("file-ops") == {"web:one": ["file-ops"]}
    assert page.files.naming("basic") == {"web:two": ["basic"]}
    assert "tool_profiles" not in load_raw(page.config)


def test_a_group_with_only_permissions_is_not_enough_to_stay_on(tmp_path: Path) -> None:
    page = Page(tmp_path, PERMISSIONS_ONLY)
    page.files.set_tools_list("web:one", ["notes", "online"])
    page.agree_default(["notes", "online"])
    squads = {"crew": ("notes", "online")}
    left = "web:one\nsquad crew\nthe default for new squad members"
    before = page.config.read_text()

    with pytest.raises(GroupError, match=f"take its place:\n{left}$"):
        page.groups.delete("notes", None, others=[], agreed="", squads=squads)
    with pytest.raises(GroupError, match="another group"):
        page.groups.delete("notes", "online", others=[], agreed="", squads=squads)
    assert page.config.read_text() == before
    assert page.files.naming("notes") == {"web:one": ["notes", "online"]}

    with pytest.raises(SquadsFirstError) as first:
        page.groups.delete("notes", "basic", others=[], agreed="", squads=squads)
    assert first.value.moves == {"crew": ["basic", "online"]}
    page.groups.delete("notes", "basic", others=[], agreed="", squads=first.value.moves)
    assert page.files.naming("basic") == {"web:one": ["basic", "online"]}
    assert page.default() == (["basic", "online"], ("basic", "online"))


def test_an_agent_never_loses_its_group_without_a_replacement(page: Page) -> None:
    page.files.set_tools_list("web:odd", ["notes", "gone"])
    with pytest.raises(GroupError, match="web:odd"):  # gone is no group
        page.groups.delete("notes", None, others=[], agreed="")
    path = page.agent("helper", "notes")
    with pytest.raises(GroupError, match="helper"):
        page.groups.delete("notes", None, others=[], agreed="")
    page.groups.delete("notes", "basic", others=[], agreed="")
    assert 'tool_profile: "basic"' in path.read_text()


def test_an_agent_with_several_groups_is_found_and_moved_by_each(page: Page) -> None:
    path = page.agent_with("helper", "notes", "readonly", "terminal")
    assert page.group("notes")["agents"] == page.group("terminal")["agents"]
    assert page.group("notes")["agents"] == ["helper"]
    assert page.group("notes")["stranded"] == []  # it has two more

    page.save("diary", was="notes")
    assert '["diary", "readonly", "terminal"]' in path.read_text()

    page.groups.delete("terminal", None, others=[], agreed="")
    assert '["diary", "readonly"]' in path.read_text()

    page.agent_with("helper", "diary")
    assert page.group("diary")["stranded"] == ["subagent helper"]
    with pytest.raises(GroupError, match="helper"):
        page.groups.delete("diary", None, others=[], agreed="")
    page.groups.delete("diary", "basic", others=[], agreed="")
    assert '["basic"]' in path.read_text()


def test_a_rename_reaches_an_agent_file_that_mixes_the_old_key_with_tools(
    page: Page,
) -> None:
    path = page.agent("old", "notes")
    path.write_text(path.read_text().replace("\n---\nhi", "\ntools: [shell]\n---\nhi"))
    assert page.group("notes")["agents"] == ["old"]
    page.save("diary", was="notes")
    assert 'tool_profile: "diary"\ntools: [shell]' in path.read_text()


def test_the_page_names_the_squads_that_start_members_on_a_group(page: Page) -> None:
    squads = {"crew": ("notes", "gone"), "site": ("notes", "basic"), "shop": ()}
    groups = {g["name"]: g for g in page.groups.read({}, squads)["groups"]}
    assert groups["notes"]["squads"] == ["crew", "site"]
    assert groups["notes"]["stranded"] == ["squad crew"]  # gone is no group
    assert groups["basic"]["squads"] == ["site"]
    assert groups["terminal"]["squads"] == [] and "gone" not in groups


def test_a_rename_waits_until_the_squads_have_the_new_name(page: Page) -> None:
    page.files.set_tools_list("web:a", ["notes"])
    before = page.config.read_text()
    squads = {"crew": ("basic", "notes"), "shop": ("basic",)}

    with pytest.raises(SquadsFirstError) as first:
        page.save("diary", was="notes", squads=squads)
    assert first.value.moves == {"crew": ["basic", "diary"]}
    assert page.config.read_text() == before
    assert page.files.naming("notes") == {"web:a": ["notes"]}

    page.save("diary", was="notes", squads={**squads, **first.value.moves})
    assert page.files.naming("diary") == {"web:a": ["diary"]}


def test_a_delete_replaces_only_a_squads_last_group(page: Page) -> None:
    squads = {"crew": ("notes",), "odd": ("notes", "gone"), "site": ("notes", "basic")}
    with pytest.raises(GroupError, match=r"take its place:\nsquad crew\nsquad odd$"):
        page.groups.delete("notes", None, others=[], agreed="", squads=squads)

    with pytest.raises(SquadsFirstError) as first:
        page.groups.delete("notes", "texting", others=[], agreed="", squads=squads)
    assert first.value.moves == {
        "crew": ["texting"],
        "odd": ["texting", "gone"],
        "site": ["basic"],
    }
    assert "notes" in page.names()


def test_a_squad_keeps_a_group_whose_broken_entry_goes(page: Page) -> None:
    page.config.write_text("tool_profiles: {basic: {allow: 1}}\n")
    squads = {"crew": ("basic",)}
    page.groups.delete("basic", None, others=[], agreed="", squads=squads)
    assert page.group("basic")["problem"] is None


async def test_the_page_names_the_running_subagents_that_have_a_group(
    page: Page,
) -> None:
    given = [["basic"], ["notes", "readonly"]]
    await page.pool.spawn("web:a", "web", RESEARCHER, "dig", groups=given)
    try:
        assert page.group("notes")["agents"] == ["researcher (running in web:a)"]
        assert page.group("notes")["stranded"] == []  # it just loses the tools
        page.save("diary", was="notes")
        assert page.group("diary")["agents"] == ["researcher (running in web:a)"]
        assert given == [["basic"], ["diary", "readonly"]]
    finally:
        await page.pool.aclose()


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
    assert page.save("notes", was="notes", **change, agreed=question) is None
    assert page.save("notes", was="notes", others=["+1555"]) is None  # nothing new


def test_a_replacement_that_gives_other_people_more_asks_too(page: Page) -> None:
    page.files.set_tools_list("+1555", ["notes"])
    question = page.groups.delete("notes", "terminal", others=["+1555"], agreed="")
    assert question is not None and "+1555" in question
    assert "notes" in page.names()
    page.groups.delete("notes", "terminal", others=["+1555"], agreed=question)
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

    question = page.groups.delete("developer", None, others=["+1555"], agreed="")

    assert question is not None
    assert "+1555" in question and "terminal commands" in question
    assert page.group("developer")["problem"]
    assert page.sets.lists["developer"].allow == ("reply",)
    page.groups.delete("developer", None, others=["+1555"], agreed=question)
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


READER_BLOCK = """\
    # whose chats
    permissions:  # asked for in May
      # every one
      chats: all  # not only its own
"""
READER = f"""\
tool_profiles:
  notes: {{allow: [reply]}}
  # reads for me
  reader:
    allow:
      - reply  # answers
      - load_skill
{READER_BLOCK}    deny: [shell]

  # the last one
  last: {{allow: [reply]}}
# the port
web_port: 9000
"""


@pytest.mark.parametrize(
    ("name", "changes"),
    [
        ("reader", {"allow": ["reply"]}),
        ("reader", {"allow": ["load_skill", "read_file"], "deny": []}),
        ("reader", {"color": "teal"}),
        ("diary", {}),
        ("diary", {"allow": ["read_file"], "deny": [], "color": "teal"}),
    ],
)
def test_a_changed_or_renamed_group_keeps_its_permissions_block(
    tmp_path: Path, name: str, changes: dict[str, Any]
) -> None:
    page = Page(tmp_path, READER)

    page.save(name, was="reader", **changes)
    page.groups.reorder(page.names()[::-1])

    text = page.config.read_text()
    assert text.count(READER_BLOCK) == 1
    assert f"\n  # reads for me\n  {name}:\n    allow:\n" in text
    assert "\n\n  # the last one\n  last: {allow: [reply]}\n" in text
    assert "\n# the port\nweb_port: 9000\n" in text
    assert page.sets.lists[name].permissions == Permissions("all")
    assert page.group(name)["permissions"]["chats"] == "all"


def test_a_block_written_on_one_line_is_kept_by_a_rename(tmp_path: Path) -> None:
    entry = "{allow: [reply], permissions: {chats: all}}"
    page = Page(tmp_path, f"tool_profiles:\n  reader: {entry}  # mine\n# end\n")
    page.save("diary", was="reader")
    text = page.config.read_text()
    assert f"  diary: {entry} " in text and "reader" not in text
    assert (text.count(" # mine\n"), text.count("# end\n")) == (1, 1)


def test_the_page_says_which_groups_read_every_chat(tmp_path: Path) -> None:
    page = Page(tmp_path, READER)
    found = {g["name"]: g["permissions"] for g in page.groups.read({})["groups"]}
    reads = [name for name, block in found.items() if block["chats"] == "all"]
    assert sorted(reads) == ["full", "reader"]


@pytest.mark.parametrize("now", ["{chats: own}", "{chats: nonsense}", None])
def test_permissions_changed_in_the_file_meanwhile_are_not_overwritten(
    tmp_path: Path, now: str | None
) -> None:
    config = "tool_profiles: {a: {allow: [reply], permissions: {chats: all}}}\n"
    page = Page(tmp_path, config)
    seen = {key: page.group("a")[key] for key in ("allow", "deny", "permissions")}
    block = f", permissions: {now}" if now else ""
    page.config.write_text(f"tool_profiles: {{a: {{allow: [reply]{block}}}}}\n")

    with pytest.raises(GroupError, match="changed"):
        page.save("a", was="a", before=seen, color="teal")


READS_ALL = """\
tool_profiles:
  reader: {allow: [reply], permissions: {chats: all}}
  plain: {allow: [reply]}
"""


@pytest.mark.parametrize(
    ("own", "asks"), [(None, True), ("own", False), ("all", False)]
)
def test_a_replacement_that_reads_every_chat_asks_unless_the_chat_has_its_own_word(
    tmp_path: Path, own: Any, asks: bool
) -> None:
    page = Page(tmp_path, READS_ALL)
    page.files.set_tools_list("+1555", ["plain"])
    page.files.set_permission("+1555", "chats", own)
    before = page.sets.permissions("+1555", other_people=True).chats

    question = page.groups.delete("plain", "reader", others=["+1555"], agreed="")

    assert (question is not None) is asks
    if question is not None:
        assert question.endswith("\n+1555: reading all your chats")
        assert "plain" in page.names()
        assert page.sets.permissions("+1555", other_people=True).chats == "own"
        page.groups.delete("plain", "reader", others=["+1555"], agreed=question)
        before = "all"
    assert page.sets.permissions("+1555", other_people=True).chats == before


def test_new_tools_and_every_chat_are_asked_about_together(tmp_path: Path) -> None:
    page = Page(tmp_path, READS_ALL)
    page.files.set_tools_list("+1555", ["plain"])
    page.config.write_text(
        READS_ALL.replace(
            "plain: {allow: [reply]",
            "plain: {allow: [reply, shell], permissions: {chats: all}",
        )
    )

    question = page.save("new", allow=["reply"], others=["+1555"])

    assert question is not None and question.count("+1555") == 1
    assert "terminal commands" in question and "reading all your chats" in question


def test_a_rename_a_chat_already_names_asks_about_every_chat(tmp_path: Path) -> None:
    page = Page(tmp_path, READS_ALL)
    page.files.set_tools_list("+1555", ["diary"])  # no group yet, so it has nothing
    question = page.save("diary", was="reader", others=["+1555"])
    assert question is not None and "+1555: reading all your chats" in question
    page.files.set_tools_list("+1777", ["reader"])
    assert page.save("other", was="reader", others=["+1777"]) is None  # has it already


def test_a_broken_entry_going_asks_about_a_group_that_now_reads_every_chat(
    tmp_path: Path,
) -> None:
    page = Page(tmp_path, READS_ALL)
    page.files.set_tools_list("+1555", ["plain"])
    page.config.write_text(
        "tool_profiles:\n  basic: {allow: 1}\n"
        "  plain: {allow: [reply], permissions: {chats: all}}\n"
    )

    question = page.groups.delete("basic", None, others=["+1555"], agreed="")

    assert question is not None and "+1555: reading all your chats" in question
    assert page.group("basic")["problem"]


def test_a_saved_change_to_who_reads_every_chat_applies_at_once(
    tmp_path: Path,
) -> None:
    page = Page(tmp_path, READS_ALL)
    page.files.set_tools_list("web:a", ["plain"])

    def reads() -> bool:
        return page.sets.permissions("web:a", other_people=False).chats == "all"

    assert not reads()
    page.config.write_text(
        READS_ALL.replace("reply]}", "reply], permissions: {chats: all}}")
    )
    page.save("new", allow=["reply"])
    assert reads()
    page.config.write_text(READS_ALL)
    page.save("new", allow=["reply"])
    assert not reads()


def test_a_new_group_never_reads_every_chat(page: Page) -> None:
    page.save("copy", allow=["*"])  # what full offers
    assert page.profiles()["copy"] == {"allow": ["*"]}
    assert not any(page.group("copy")["permissions"].values())
    page.files.set_tools_list("web:a", ["copy"])
    assert page.sets.permissions("web:a", other_people=False).chats == "own"


FUTURE = "\nNew chats with other people: "


def test_a_wider_default_group_asks_for_the_chats_made_later(page: Page) -> None:
    question = page.save("texting", was="texting", allow=["reply", "shell"])

    assert question is not None and FUTURE + "terminal commands" in question
    assert "shell" not in page.sets.lists["texting"].allow
    page.save("texting", was="texting", allow=["reply", "shell"], agreed=question)
    assert "shell" in page.sets.lists["texting"].allow
    assert page.save("texting", was="texting", color="teal") is None


def test_a_default_group_that_reads_every_chat_asks_for_the_chats_made_later(
    page: Page,
) -> None:
    page.config.write_text(
        "tool_profiles: {texting: {allow: [reply], permissions: {chats: all}}}\n"
    )
    question = page.save("new", allow=["reply"])
    assert question is not None and question.endswith(FUTURE + "reading all your chats")


def test_a_question_that_changed_since_it_was_agreed_to_is_asked_again(
    page: Page,
) -> None:
    page.files.set_tools_list("+1555", ["notes"])
    page.files.set_tools_list("+1666", ["notes"])
    change = {"allow": ["shell"], "others": ["+1555"]}
    first = page.save("notes", was="notes", **change)
    assert first is not None

    change["others"].append("+1666")
    second = page.save("notes", was="notes", **change, agreed=first)

    assert second is not None and "+1666" in second
    assert "shell" not in page.sets.lists["notes"].allow
    assert page.save("notes", was="notes", **change, agreed=second) is None


@pytest.mark.parametrize("name", ["readonly", "full"])
def test_an_entry_by_a_name_that_is_not_a_group_goes_and_moves_nobody(
    page: Page, name: str
) -> None:
    path = page.agent("helper", name)
    page.files.set_tools_list("web:a", [name])
    text = path.read_text()
    page.config.write_text(CONFIG.replace("\n# the", f"\n  {name}: {{}}\n# the"))
    shown = page.group(name)
    assert shown["problem"] and shown["shipped"]

    assert page.groups.delete(name, "basic", others=[], agreed="") is None

    assert name not in page.profiles()
    assert path.read_text() == text
    assert page.files.naming(name) == {"web:a": [name]}


@pytest.fixture(params=["not: [yaml", "tools: {set: 7}", "link"])
def unread(page: Page, request: pytest.FixtureRequest) -> str:
    """A chat whose Settings.yaml doesn't say which groups it is on."""
    page.files.set_tools_list("web:a", ["notes"])
    folder = page.files.settings_path("+1555").parent
    if request.param == "link":
        folder.symlink_to(page.files.settings_path("web:a").parent)
    else:
        folder.mkdir(parents=True)
        (folder / "Settings.yaml").write_text(request.param)
    return "+1555"


def test_what_may_widen_a_chat_whose_file_cannot_be_read_is_refused(
    page: Page, unread: str
) -> None:
    before = page.config.read_text()
    match = rf"Settings\.yaml.*:\n\{unread}$"

    with pytest.raises(GroupError, match=match):
        page.save("notes", was="notes", allow=["read_file", "shell"])
    with pytest.raises(GroupError, match=match):
        page.save("diary", was="notes")
    with pytest.raises(GroupError, match=match):
        page.groups.delete("notes", "basic", others=[], agreed="")

    assert page.config.read_text() == before
    assert page.files.naming("notes") == {"web:a": ["notes"]}


def test_what_widens_nothing_goes_on_past_a_file_that_cannot_be_read(
    page: Page, unread: str
) -> None:
    page.save("notes", was="notes", color="rust")
    page.save("notes", was="notes", allow=["read_file"])
    page.groups.reorder(page.names()[::-1])
    assert page.profiles()["notes"] == {"allow": ["read_file"], "color": "rust"}


def test_a_built_in_group_coming_back_wider_is_refused_past_such_a_file(
    page: Page, unread: str
) -> None:
    page.config.write_text("tool_profiles: {file-ops: {allow: [read_file]}}\n")
    page.save("texting", was="texting", color="teal")
    text = page.config.read_text().replace("allow: [read_file]", "allow: 1")
    page.config.write_text(text)
    with pytest.raises(GroupError, match="Settings"):
        page.groups.delete("file-ops", None, others=[], agreed="")


def _notices(page: Page) -> str:
    return "\n".join(page.groups.read({})["notices"])


def test_the_default_for_new_squad_members_is_saved_and_used_at_once(
    page: Page,
) -> None:
    assert page.group("developer")["default"] and not page.group("notes")["default"]

    page.groups.set_new_members(["notes", "basic", "notes"])

    assert page.default() == (["notes", "basic"], ("notes", "basic"))
    choices = page.groups.read({})["new_members"]
    assert [c["name"] for c in choices if c["chosen"]] == ["basic", "notes"]
    assert load_config(page.config).new_member_groups == ("notes", "basic")
    assert "# the port\nweb_port: 9000" in page.config.read_text()


@pytest.mark.parametrize("names", [[], ["gone"], ["basic", "readonly"]])
def test_a_default_that_cannot_be_used_is_refused(page: Page, names: list[str]) -> None:
    before = page.config.read_text()
    with pytest.raises(GroupError):
        page.groups.set_new_members(names)
    assert page.config.read_text() == before
    assert page.default() == (None, ("developer",))


def test_a_rename_and_a_delete_follow_into_the_default(page: Page) -> None:
    page.groups.set_new_members(["notes", "terminal"])

    page.save("papers", was="notes")
    assert page.default() == (["papers", "terminal"], ("papers", "terminal"))

    page.groups.delete("terminal", None, others=[], agreed="")
    assert page.default() == (["papers"], ("papers",))

    assert page.group("papers")["stranded"] == ["the default for new squad members"]
    with pytest.raises(GroupError, match="default for new squad members"):
        page.groups.delete("papers", None, others=[], agreed="")
    page.groups.delete("papers", "basic", others=[], agreed="")
    assert page.default() == (["basic"], ("basic",))


@pytest.mark.parametrize("name", ["developer", "full"])
def test_a_built_in_group_put_back_stays_the_default(page: Page, name: str) -> None:
    page.groups.set_new_members([name])
    page.save(name, was=name, deny=["server:mail"])
    assert page.group(name)["changed"]

    assert page.groups.delete(name, None, others=[], agreed="") is None
    assert not page.group(name)["changed"]
    assert page.default() == ([name], (name,))


def test_a_change_of_another_group_leaves_an_unset_default_unset(page: Page) -> None:
    page.save("papers", was="notes")
    page.groups.delete("papers", None, others=[], agreed="")
    assert page.default() == (None, ("developer",))


@pytest.mark.parametrize("change", ["rename", "delete"])
def test_a_change_that_fails_leaves_the_default(
    page: Page, monkeypatch: pytest.MonkeyPatch, change: str
) -> None:
    page.groups.set_new_members(["notes"])
    write = edit_tool_profiles

    def fail_last(entries: Any, *args: Any, **kwargs: Any) -> None:
        if entries == {"notes": None}:
            raise OSError("disk full")
        write(entries, *args, **kwargs)

    monkeypatch.setattr(permission_groups, "edit_tool_profiles", fail_last)
    with pytest.raises(GroupError, match="Nothing was changed"):
        if change == "rename":
            page.save("papers", was="notes")
        else:
            page.groups.delete("notes", "basic", others=[], agreed="")
    assert page.default() == (["notes"], ("notes",))
    assert "notes" in page.names() and "papers" not in page.names()


def test_a_default_that_is_gone_is_said_until_it_is_fixed(page: Page) -> None:
    page.config.write_text(CONFIG + "new_member_groups: [gone, basic]\n")
    page.save("notes", was="notes")  # a save applies the hand edit
    assert page.sets.new_members == ("gone", "basic")
    assert "names gone" in _notices(page)
    missing = [c for c in page.groups.read({})["new_members"] if c["missing"]]
    assert missing == [{"name": "gone", "chosen": True, "missing": True}]

    page.groups.set_new_members(["basic"])
    assert _notices(page) == ""


def test_the_owner_is_told_to_untick_a_default_that_is_gone(page: Page) -> None:
    page.config.write_text(CONFIG + "new_member_groups: [gone, basic]\n")
    assert "untick gone" in _notices(page)
    with pytest.raises(GroupError, match="Untick gone") as refused:
        page.groups.set_new_members(["gone", "basic", "notes"])
    assert "Open the page again" not in str(refused.value)


def test_a_group_with_only_permissions_can_be_the_default(tmp_path: Path) -> None:
    page = Page(tmp_path, PERMISSIONS_ONLY)
    page.agree_default(["notes", "online"])
    assert page.default() == (["notes", "online"], ("notes", "online"))
    page.groups.set_new_members(["online"])
    assert page.default() == (["online"], ("online",))
    assert _notices(page) == ""

    with pytest.raises(GroupError, match="safe"):  # only for subagents
        page.groups.set_new_members(["safe"])


def test_a_malformed_default_is_said_and_can_be_saved_over(page: Page) -> None:
    page.config.write_text(CONFIG + "new_member_groups: []\n")
    assert "must be a list" in _notices(page)
    assert page.sets.new_members == ("developer",)

    page.groups.set_new_members(["basic"])
    assert page.default() == (["basic"], ("basic",))
    assert _notices(page) == ""


def test_a_default_changed_by_hand_is_not_running_yet(page: Page) -> None:
    page.config.write_text(CONFIG + "new_member_groups: [basic]\n")
    assert "changed by hand" in _notices(page)
    assert page.sets.new_members == ("developer",)


def test_the_page_says_which_tools_are_off_by_default(page: Page) -> None:
    tools = page.groups.read({})["tools"]
    assert [tool["name"] for tool in tools if tool["opt_in"]] == ["mcp_mail_send"]


def test_naming_an_opt_in_server_asks_where_other_people_would_get_it(
    page: Page,
) -> None:
    page.save("wide", allow=["*"])
    page.files.set_tools_list("+1555", ["wide"])
    named = ["*", "server:mail"]
    asked = page.save("wide", was="wide", allow=named, others=["+1555"])
    assert asked is not None and "+1555" in asked


NOTHING = {"chats": None, "internet": None, "files": None}


def test_a_group_is_given_permissions_and_loses_them_again(page: Page) -> None:
    given = {**NOTHING, "chats": "all", "files": "any"}
    page.save("notes", was="notes", permissions=given)
    assert page.sets.lists["notes"].permissions == Permissions("all", None, "any")
    assert load_config(page.config).tool_profiles["notes"] == page.sets.lists["notes"]
    assert "# the port\nweb_port: 9000\n" in page.config.read_text()

    page.save("notes", was="notes", permissions=NOTHING)
    assert page.sets.lists["notes"].permissions == Permissions()
    assert "permissions" not in page.profiles()["notes"]


def test_one_permission_changed_keeps_the_rest_of_its_block(tmp_path: Path) -> None:
    page = Page(tmp_path, READER)
    now = page.group("reader")["permissions"]
    page.save("reader", was="reader", permissions={**now, "files": "any"})
    text = page.config.read_text()
    assert READER_BLOCK in text and "      files: any\n" in text
    page.save("reader", was="reader", permissions={**now, "files": None})
    assert page.config.read_text() == text.replace("      files: any\n", "")


def test_a_group_with_permissions_and_no_tool_is_one_for_chats(page: Page) -> None:
    with pytest.raises(GroupError, match="at least one tool or permission"):
        page.save("reach", permissions=NOTHING)
    given = {**NOTHING, "files": "any"}
    page.save("reach", permissions=given, deny=["shell"])
    # A deny would make it a group that gives a subagent every other tool.
    made = page.sets.lists["reach"]
    assert made == ToolProfile(permissions=Permissions(files="any"))
    assert not made.for_subagents and "reach" in page.sets.list_names()


def test_a_group_for_subagents_gets_no_permission(tmp_path: Path) -> None:
    page = Page(tmp_path, "tool_profiles: {most: {deny: [shell]}}\n")
    given = {**NOTHING, "chats": "all"}
    with pytest.raises(GroupError, match="only for subagents"):
        page.save("most", was="most", permissions=given)
    page.save("most", was="most", color="teal", permissions=NOTHING)
    page.save("most", was="most", allow=["reply"], permissions=given)
    assert page.sets.lists["most"].permissions == Permissions("all")


@pytest.mark.parametrize(
    "bad",
    [{"internet": "always"}, {"chats": True}, {"files": ["any"]}, {"disk": "any"}],
)
def test_a_permission_that_is_no_choice_is_refused(
    page: Page, bad: dict[str, object]
) -> None:
    before = page.config.read_text()
    with pytest.raises(GroupError):
        page.save("notes", was="notes", permissions=bad)
    assert page.config.read_text() == before


def test_giving_the_internet_always_asks_and_taking_it_never_does(page: Page) -> None:
    given = {**NOTHING, "internet": "yes"}
    asked = page.save("notes", was="notes", permissions=given)
    assert asked is not None and "programs on this computer" in asked
    assert "Other people" not in asked and "permissions" not in page.profiles()["notes"]
    assert page.save("notes", was="notes", permissions=given, agreed=asked) is None
    assert load_config(page.config).tool_profiles["notes"].permissions.internet == "yes"
    assert page.save("notes", was="notes", color="gold", permissions=given) is None
    assert page.save("notes", was="notes", permissions=NOTHING) is None


@pytest.mark.parametrize(
    ("name", "wide"), [("chats", "all"), ("internet", "yes"), ("files", "any")]
)
def test_a_permission_other_people_would_get_is_asked_about(
    page: Page, name: str, wide: str
) -> None:
    page.files.set_tools_list("+1555", ["notes"])
    change: dict[str, Any] = {"permissions": {**NOTHING, name: wide}}
    asked = page.save("notes", was="notes", others=["+1555"], **change)
    assert asked is not None
    assert "\n+1555: " in "\n" + asked and "Other people" in asked
    assert PERMISSION_WORDS[name][1] in asked
    done = page.save("notes", was="notes", others=["+1555"], agreed=asked, **change)
    assert done is None


def test_a_subagents_groups_internet_is_asked_about_once_chats_can_have_it(
    tmp_path: Path,
) -> None:
    entry = "{deny: [shell], permissions: {internet: 'yes'}}"
    page = Page(tmp_path, f"tool_profiles: {{most: {entry}}}\n")
    page.files.set_tools_list("web:a", ["most"])
    asked = page.save("most", was="most", allow=["reply"])
    assert asked is not None and "Every chat with this group" in asked
    assert page.save("most", was="most", allow=["reply"], agreed=asked) is None


ONLINE = """\
tool_profiles:
  notes: {allow: [read_file]}
  net: {allow: [reply], permissions: {internet: 'yes'}}
"""


def test_a_replacement_that_gives_the_internet_asks_for_who_newly_gets_it(
    tmp_path: Path,
) -> None:
    page = Page(tmp_path, ONLINE)
    page.files.set_tools_list("web:a", ["notes"])
    page.files.set_tools_list("web:set", ["notes"])
    page.files.set_permission("web:set", "internet", "ask")  # its own word stays
    page.files.set_tools_list("web:has", ["notes", "net"])
    page.files.set_tools_list("+1555", ["notes"])
    squads = {"crew": ["notes"], "site": ["notes", "net"], "shop": ["basic"]}
    others = ["+1555"]

    asked = page.groups.delete("notes", "net", others=others, agreed="", squads=squads)
    assert asked is not None
    first, *lines = asked.split("\n")
    assert "internet" in first and "programs on this computer" in first
    assert lines[:3] == [
        "Chat web:a",
        "New members of squad crew",
        "Other people in these chats could newly steer:",
    ]
    assert lines[3].startswith("+1555: ") and len(lines) == 4

    # The squads move first; what is left to ask was agreed to with them.
    with pytest.raises(SquadsFirstError):
        page.groups.delete("notes", "net", others=others, agreed=asked, squads=squads)
    moved = {**squads, "crew": ["net"], "site": ["net"]}
    done = page.groups.delete("notes", "net", others=others, agreed=asked, squads=moved)
    assert done is None and "notes" not in page.profiles()


def test_a_replacement_that_gives_new_squad_members_the_internet_asks(
    tmp_path: Path,
) -> None:
    page = Page(tmp_path, ONLINE)
    page.groups.set_new_members(["notes"])

    asked = page.groups.delete("notes", "net", others=[], agreed="")
    assert asked is not None
    assert asked.split("\n")[1:] == ["New squad members, by default"]
    assert page.default() == (["notes"], ("notes",))
    assert page.groups.delete("notes", "net", others=[], agreed=asked) is None
    assert page.default() == (["net"], ("net",))


def test_a_default_that_gives_the_internet_is_saved_only_once_it_is_agreed(
    tmp_path: Path,
) -> None:
    page = Page(tmp_path, ONLINE)
    before = page.default()
    asked = page.groups.set_new_members(["basic", "net"])
    assert asked is not None
    first, *lines = asked.split("\n")
    assert "internet" in first and lines == ["New squad members, by default"]
    assert page.default() == before
    assert page.groups.set_new_members(["basic", "net"], agreed="yes") == asked

    assert page.groups.set_new_members(["basic", "net"], agreed=asked) is None
    assert page.default() == (["basic", "net"], ("basic", "net"))
    # They have it already.
    assert page.groups.set_new_members(["net"]) is None
    assert page.default() == (["net"], ("net",))


def test_a_default_without_the_internet_is_saved_at_once(tmp_path: Path) -> None:
    page = Page(tmp_path, ONLINE)
    assert page.groups.set_new_members(["notes", "basic"]) is None
    assert page.default() == (["notes", "basic"], ("notes", "basic"))


@pytest.mark.parametrize("default", [["basic"], ["notes", "net"], ["notes", "basic"]])
def test_a_default_that_gets_no_new_internet_is_not_asked_about(
    tmp_path: Path, default: list[str]
) -> None:
    page = Page(tmp_path, ONLINE)
    page.agree_default(default)
    assert page.groups.delete("notes", "net", others=[], agreed="") is None


def test_an_agreement_to_less_does_not_cover_more(tmp_path: Path) -> None:
    page = Page(tmp_path, ONLINE)
    page.files.set_tools_list("web:a", ["notes"])
    first = page.groups.delete("notes", "net", others=[], agreed="")
    page.files.set_tools_list("web:b", ["notes"])
    assert first is not None
    second = page.groups.delete("notes", "net", others=[], agreed=first)
    assert second is not None and "\nChat web:b" in second


def test_putting_back_a_shipped_group_that_gives_the_internet_asks(
    tmp_path: Path,
) -> None:
    page = Page(tmp_path, "tool_profiles: {memory: {allow: [reply]}}\n")
    net = ToolProfile(("read_file",), permissions=Permissions(internet="yes"))
    page.sets._shipped["memory"] = net
    asked = page.groups.delete("memory", None, others=[], agreed="")
    assert asked is not None and "Every chat with this group" in asked
    assert page.groups.delete("memory", None, others=[], agreed=asked) is None


@pytest.mark.parametrize("name", ["texting", "full"])
def test_a_group_chats_start_on_needs_a_tool_beside_its_permissions(
    page: Page, name: str
) -> None:
    given = {**NOTHING, "files": "any"}
    with pytest.raises(GroupError, match=f"{name} needs at least one tool"):
        page.save(name, was=name, allow=[], deny=[], permissions=given)


def test_a_yes_for_a_squad_is_none_for_a_chat_named_like_its_line(
    tmp_path: Path,
) -> None:
    page = Page(tmp_path, ONLINE)
    squads = {"crew": ["notes"]}
    asked = page.groups.delete("notes", "net", others=[], agreed="", squads=squads)
    assert asked is not None and "New members of squad crew" in asked
    page.files.set_tools_list("New members of squad crew", ["notes"])
    again = page.groups.delete("notes", "net", others=[], agreed=asked, squads=squads)
    assert again is not None and "Chat New members of squad crew" in again
