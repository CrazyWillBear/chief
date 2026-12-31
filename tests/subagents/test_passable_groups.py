"""PassableGroups: which permission groups a chat can pass on, and what they say.

A chat passes on a group only when it is offered what the group admits, so a
subagent never gets a tool its chat was not offered.
"""

from pathlib import Path

from chief.agent.mcp_globs import McpGlobs
from chief.agent.tool_sets import ToolSets
from chief.config import ToolProfile
from chief.persistence.session_files import SessionFiles
from chief.provider.base import ToolSpec
from chief.subagents.passable import PassableGroups
from chief.tools import ToolContext

THREAD = "cli:chat"
CONTEXT = ToolContext(THREAD, "cli")
PROFILES = {
    "lean": ToolProfile(allow=("read_file", "shell")),
    "wide": ToolProfile(deny=("shell",)),
    "docs": ToolProfile(allow=("mcp_*",)),
}


def spec(name: str, read_only: bool = False) -> ToolSpec:
    return ToolSpec(name=name, description=".", parameters={}, read_only=read_only)


SPECS = [
    spec("read_file", read_only=True),
    spec("shell"),
    spec("write_file"),
    spec("send_msg"),
    spec("mcp_docs_search"),
    spec("finish"),
]


def passable(
    tmp_path: Path, *, other_people: bool = False
) -> tuple[PassableGroups, McpGlobs, SessionFiles]:
    files = SessionFiles(tmp_path / "chats")
    mcp = McpGlobs(files)
    groups = PassableGroups(
        ToolSets(files, PROFILES),
        lambda: SPECS,
        lambda channel, thread: not other_people,
        lambda: mcp,
    )
    return groups, mcp, files


def test_readonly_and_full_are_always_passable(tmp_path: Path) -> None:
    groups, _, _ = passable(tmp_path)
    assert {"readonly", "full"} <= set(groups.names(CONTEXT))


def test_no_list_takes_the_place_of_readonly(tmp_path: Path) -> None:
    # config.yaml can't define it; this is one a package registered.
    fake = {"readonly": ToolProfile(allow=("shell",))}
    files = SessionFiles(tmp_path / "chats")
    groups = PassableGroups(
        ToolSets(files, PROFILES, package_lists=fake),
        lambda: SPECS,
        lambda channel, thread: True,
        lambda: McpGlobs(files),
    )
    admits = groups.layer(["readonly"], (), ())
    assert [s.name for s in SPECS if admits(s)] == ["read_file"]
    assert groups.names(CONTEXT).count("readonly") == 1


def test_a_list_the_chat_names_is_passable_even_with_a_tool_off(tmp_path: Path) -> None:
    groups, _, files = passable(tmp_path)
    files.set_tools_list(THREAD, ["lean"])
    files.set_tools_off(THREAD, {"shell": "owner"})
    assert "lean" in groups.names(CONTEXT)


def test_a_config_list_is_passable_when_the_chat_is_offered_all_of_it(
    tmp_path: Path,
) -> None:
    groups, _, _ = passable(tmp_path)
    assert "lean" in groups.names(CONTEXT)


def test_a_list_missing_one_tool_is_not_passable(tmp_path: Path) -> None:
    groups, _, files = passable(tmp_path)
    files.set_tools_off(THREAD, {"shell": "owner"})
    assert "lean" not in groups.names(CONTEXT)


def test_a_list_with_a_hidden_mcp_tool_is_not_passable(tmp_path: Path) -> None:
    groups, mcp, _ = passable(tmp_path)
    mcp.registered.add("mcp_docs_search")
    mcp.load(THREAD)
    mcp.set_hidden(THREAD, ("mcp_*",))
    assert "docs" not in groups.names(CONTEXT)


def test_a_chat_with_other_people_passes_on_only_what_it_is_offered(
    tmp_path: Path,
) -> None:
    groups, _, _ = passable(tmp_path, other_people=True)
    names = groups.names(CONTEXT)
    assert "texting" in names
    assert "lean" not in names


def test_describe_follows_the_chat_live(tmp_path: Path) -> None:
    groups, _, files = passable(tmp_path)
    files.set_tools_off(THREAD, {"shell": "owner"})
    assert "- lean:" not in groups.describe(CONTEXT)
    files.set_tools_off(THREAD, {})
    described = groups.describe(CONTEXT)
    assert described.startswith("Permission groups you can pass on:")
    assert "- readonly: this chat's read-only tools" in described
    assert "- full: everything this chat has" in described
    assert "- lean: read_file, shell" in described
    assert "- wide: every tool except shell" in described


def test_problem_names_the_fix(tmp_path: Path) -> None:
    groups, _, files = passable(tmp_path)
    assert (groups.problem(CONTEXT, [], False) or "").startswith(
        "name permission_groups for this subagent (pick from: readonly, "
    )
    assert groups.problem(CONTEXT, [], True) is None
    assert (groups.problem(CONTEXT, ["nope"], False) or "").startswith(
        "unknown permission group 'nope' (pick from: "
    )
    assert groups.problem(CONTEXT, ["lean"], False) is None
    files.set_tools_off(THREAD, {"shell": "owner"})
    assert (groups.problem(CONTEXT, ["lean"], False) or "").startswith(
        "this chat can't pass on permission group 'lean' (pick from: "
    )
