"""PassableGroups: which permission groups a chat can pass on, and what they say.

A chat passes on a group only when it is offered what the group admits, so a
subagent never gets a tool its chat was not offered.
"""

from pathlib import Path

import pytest

from chief.agent.mcp_globs import McpGlobs
from chief.agent.tool_sets import ToolSets
from chief.config import ToolProfile
from chief.permissions import Permissions
from chief.persistence.session_files import SessionFiles
from chief.provider.base import ToolSpec
from chief.subagents import AgentRegistry, SpawnChecks
from chief.subagents.passable import PassableGroups
from chief.subagents.tool_filter import ToolFilterError
from chief.tools import ToolContext

THREAD = "cli:chat"
CONTEXT = ToolContext(THREAD, "cli")
PROFILES = {
    "lean": ToolProfile(allow=("read_file", "shell")),
    "wide": ToolProfile(deny=("shell",)),
    "docs": ToolProfile(allow=("mcp_*",)),
    "mixed": ToolProfile(
        allow=("read_file", "mcp_docs_search", "server:docs", "mcp_*", "shell"),
        deny=("write_*", "mcp_docs_s*"),
    ),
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
        {"mcp_docs_search": "docs"},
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
    admits = groups.layer(CONTEXT, ["readonly"], (), ())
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


def test_a_chat_with_other_people_hears_of_no_group_but_its_own(
    tmp_path: Path,
) -> None:
    groups, _, files = passable(tmp_path, other_people=True)
    assert groups.names(CONTEXT) == ["readonly", "full", "texting"]

    files.set_tools_list(THREAD, ["lean"])
    # Every other group it is offered in full is the owner's, not its own.
    assert groups.names(CONTEXT) == ["readonly", "full", "lean"]
    # Trying names out tells it nothing either.
    ghost, real = (groups.problem(CONTEXT, [n], []) for n in ("ghost", "wide"))
    assert real is not None and ghost == real.replace("wide", "ghost")
    with pytest.raises(ToolFilterError) as refused:
        groups.layer(CONTEXT, ["ghost"], (), ())
    assert str(refused.value) == "unknown permission group 'ghost'"


def test_the_owners_chat_is_told_the_groups_there_are(tmp_path: Path) -> None:
    groups, _, _ = passable(tmp_path)
    with pytest.raises(ToolFilterError, match=r"'ghost' \(known: readonly, .*lean"):
        groups.layer(CONTEXT, ["ghost"], (), ())


@pytest.mark.parametrize("other_people", [False, True])
def test_a_summary_names_no_tool_the_chat_is_not_offered(
    tmp_path: Path, other_people: bool
) -> None:
    groups, mcp, files = passable(tmp_path, other_people=other_people)
    mcp.registered.add("mcp_docs_search")
    mcp.load(THREAD)
    files.set_tools_list(THREAD, ["mixed", "docs"])
    # write_file is not in its groups, so it isn't told that one leaves it out.
    shown = "- mixed: read_file, mcp_docs_search, server:docs, mcp_*, shell except"
    assert f"{shown} mcp_docs_s*\n" in f"{groups.describe(CONTEXT)}\n"

    mcp.set_hidden(THREAD, ("mcp_*",))
    files.set_tools_off(THREAD, {"shell": "owner"})
    described = groups.describe(CONTEXT)
    assert "- mixed: read_file\n" in f"{described}\n"
    assert "- docs: nothing a subagent may use" in described
    assert "mcp" not in described and "server:" not in described


def test_a_group_with_nothing_but_permissions_is_told_as_no_tool(
    tmp_path: Path,
) -> None:
    files = SessionFiles(tmp_path / "chats")
    online = ToolProfile(permissions=Permissions(internet="yes"))
    groups = PassableGroups(
        ToolSets(files, {"online": online}),
        lambda: SPECS,
        lambda channel, thread: True,
        lambda: McpGlobs(files),
    )
    assert "online" not in groups.names(CONTEXT)
    files.set_tools_list(THREAD, ["full", "online"])
    assert "- online: nothing a subagent may use" in groups.describe(CONTEXT)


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
    assert groups.problem(CONTEXT, [], []) is None
    assert (groups.problem(CONTEXT, [], ["shell"]) or "").startswith(
        "tools adds to permission_groups, so name those too (pick from: readonly, "
    )
    assert (groups.problem(CONTEXT, ["nope"], []) or "").startswith(
        "unknown permission group 'nope' (pick from: "
    )
    assert groups.problem(CONTEXT, ["lean"], []) is None
    files.set_tools_off(THREAD, {"shell": "owner"})
    assert (groups.problem(CONTEXT, ["lean"], []) or "").startswith(
        "this chat can't pass on permission group 'lean' (pick from: "
    )


def test_a_changed_full_says_what_it_leaves_out(tmp_path: Path) -> None:
    files = SessionFiles(tmp_path / "chats")
    full = ToolProfile(("*", "mcp_docs_search"), ("server:docs", "shell"))
    sets = ToolSets(files, {"full": full}, {"mcp_docs_search": "docs"})
    files.set_tools_list(THREAD, ["full", "developer"])  # shell is this chat's besides
    groups = PassableGroups(
        sets,
        lambda: SPECS,
        lambda channel, thread: True,
        lambda: McpGlobs(files),
        {"mcp_docs_search": "docs"},
    )
    said = "- full: everything this chat has except server:docs, shell, but with "
    assert said + "mcp_docs_search\n" in groups.describe(CONTEXT) + "\n"
    admits = groups.layer(CONTEXT, ["full"], (), ())
    named = {s.name for s in SPECS if admits(s)}
    assert "mcp_docs_search" in named and "shell" not in named


def test_a_tool_hidden_from_the_chat_is_nothing_beyond_it(tmp_path: Path) -> None:
    # The run keeps the chat's hidden tools hidden, so no yes could give it one.
    groups, mcp, files = passable(tmp_path)
    files.set_tools_list(THREAD, ["lean"])
    mcp.registered.add("mcp_docs_search")
    mcp.load(THREAD)
    admits = [groups.layer(CONTEXT, ["docs"], (), ())]
    assert groups.beyond(CONTEXT, admits, ["docs"], ()) == ["mcp_docs_search"]

    mcp.set_hidden(THREAD, ("mcp_*",))

    assert groups.beyond(CONTEXT, admits, ["docs"], ()) == []


def spawn_naming(
    tmp_path: Path, groups: PassableGroups, agent: str, tool: str
) -> str | None:
    """The refusal of a spawn of ``agent`` that names ``tool``, None if it starts."""
    root = tmp_path / "agents"
    root.mkdir(exist_ok=True)
    (root / "a.md").write_text(f"---\nname: a\ndescription: d\n{agent}\n---\nGo.\n")
    checks = SpawnChecks(AgentRegistry(root), groups, set(), lambda: "m")
    plan = checks.plan(CONTEXT, "a", permission_groups=["readonly"], tools=[tool])
    return plan if isinstance(plan, str) else None


@pytest.mark.parametrize("agent", ["permission_groups: [full]", "tools: ['*']"])
def test_a_spawn_naming_an_opt_in_tool_nobody_has_is_refused(
    tmp_path: Path, agent: str
) -> None:
    groups, mcp, _ = passable(tmp_path)
    mcp.registered.add("mcp_docs_search")
    mcp.opt_in.add("mcp_docs_search")

    refused = spawn_naming(tmp_path, groups, agent, "mcp_docs_search")

    assert refused is not None and "'mcp_docs_search' is beyond" in refused
    named = "permission_groups: [full]\ntools: [server:docs]"
    assert spawn_naming(tmp_path, groups, named, "mcp_docs_search") is None


def test_a_hidden_tool_is_refused_in_the_words_of_an_unknown_one(
    tmp_path: Path,
) -> None:
    groups, mcp, _ = passable(tmp_path)
    mcp.registered.add("mcp_docs_search")
    mcp.load(THREAD)
    mcp.set_hidden(THREAD, ("mcp_*",))
    agent = "permission_groups: [full]\ntools: [mcp_docs_search]"

    hidden = spawn_naming(tmp_path, groups, agent, "mcp_docs_search")
    unknown = spawn_naming(tmp_path, groups, agent, "mcp_docs_ghost")

    assert hidden is not None and "is beyond" in hidden
    assert unknown == hidden.replace("mcp_docs_search", "mcp_docs_ghost")
