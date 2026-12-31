"""spawn_agent tool filters: permission groups, file lists and spawn narrowing.

Each spawn runs through the real spawn tool, pool and FilteredTools; the
FakeProvider records the tool list the subagent was offered.
"""

from pathlib import Path

import pytest

from chief.config import ToolProfile
from chief.persistence.session_files import SessionFiles
from chief.provider.base import Completion, ToolCall, ToolSpec
from chief.subagents import AgentDef, AgentRegistry
from chief.tools import Tool, ToolRegistry
from tests.fakes import FakeProvider, text_turn
from tests.subagents.test_skills_subagents import CONTEXT, spawn_call, spawn_registry

PROFILES = {"no-echo": ToolProfile(deny=("echo",)), "e": ToolProfile(allow=("e*",))}
# Agent files every offered() spawn can name.
AGENTS = {
    "open": "",
    "file": "permission_groups: [e]\ntools: [echo, peek]",
    "alone": "tools: [echo]",
    "everything": "permission_groups: [full]",
}


async def _peek() -> str:
    return "seen"


def registry_with_peek(tmp_path: Path, provider: FakeProvider) -> ToolRegistry:
    """echo, hidden, a read-only ``peek`` and an unflagged MCP tool."""
    registry = spawn_registry(tmp_path, provider, tool_profiles=PROFILES)
    for name, read_only in (("peek", True), ("mcp_srv_find", False)):
        spec = ToolSpec(name=name, description=".", parameters={}, read_only=read_only)
        registry.register(Tool(spec, _peek))
    return registry


def write_agent(tmp_path: Path, name: str, frontmatter: str) -> None:
    (tmp_path / "agents" / f"{name}.md").write_text(
        f"---\nname: {name}\ndescription: d\n{frontmatter}\n---\nGo.\n"
    )


def parsed(tmp_path: Path, frontmatter: str) -> AgentDef:
    (tmp_path / "agents").mkdir(exist_ok=True)
    write_agent(tmp_path, "a", frontmatter)
    definition = AgentRegistry(tmp_path / "agents").get("a")
    assert definition is not None
    return definition


async def offered(tmp_path: Path, name: str = "open", **arguments: object) -> set[str]:
    # A fresh instance per call, so one test may compare several spawns.
    root = tmp_path / str(len(list(tmp_path.iterdir())))
    root.mkdir()
    provider = FakeProvider([text_turn("ok")])
    registry = registry_with_peek(root, provider)
    for agent, frontmatter in AGENTS.items():
        write_agent(root, agent, frontmatter)
    result = await registry.dispatch(spawn_call(name=name, **arguments), CONTEXT)
    assert result == "ok"
    return {spec.name for spec in provider.tool_specs[0]}


async def test_a_spawn_naming_no_group_from_a_file_without_them_is_refused(
    tmp_path: Path,
) -> None:
    provider = FakeProvider([])
    registry = registry_with_peek(tmp_path, provider)
    write_agent(tmp_path, "open", "")
    result = await registry.dispatch(spawn_call(name="open"), CONTEXT)
    assert result.startswith(
        "error: name permission_groups for this subagent (pick from: "
    )
    assert "readonly" in result and "full" in result
    assert provider.calls == []


async def test_no_groups_from_the_file_still_run_a_spawn_that_names_full(
    tmp_path: Path,
) -> None:
    assert await offered(tmp_path, permission_groups=["full"]) == {
        "echo",
        "hidden",
        "peek",
        "mcp_srv_find",
        "finish",
    }


async def test_a_spawn_readonly_group_offers_the_read_only_specs(
    tmp_path: Path,
) -> None:
    assert await offered(tmp_path, permission_groups=["readonly"]) == {
        "peek",
        "finish",
    }


async def test_named_groups_add_up_and_tools_adds_single_tools(tmp_path: Path) -> None:
    assert await offered(tmp_path, permission_groups=["readonly"], tools=["mcp_*"]) == {
        "peek",
        "mcp_srv_find",
        "finish",
    }


async def test_deny_tools_removes_from_the_union_of_groups(tmp_path: Path) -> None:
    # no-echo admits hidden, peek and mcp_srv_find; e admits echo.
    assert await offered(
        tmp_path, permission_groups=["no-echo", "e"], deny_tools=["hidden"]
    ) == {"echo", "peek", "mcp_srv_find", "finish"}


async def test_a_config_group_and_deny_globs_apply(tmp_path: Path) -> None:
    assert await offered(
        tmp_path, permission_groups=["no-echo"], deny_tools=["mcp_*"]
    ) == {"hidden", "peek", "finish"}


async def test_the_agent_file_groups_and_tools_apply_without_spawn_groups(
    tmp_path: Path,
) -> None:
    # Group e admits echo; the file's tools add peek.
    assert await offered(tmp_path, name="file") == {"echo", "peek", "finish"}


async def test_a_file_that_names_groups_needs_none_from_the_spawn(
    tmp_path: Path,
) -> None:
    assert await offered(tmp_path, name="everything") == {
        "echo",
        "hidden",
        "peek",
        "mcp_srv_find",
        "finish",
    }


@pytest.mark.parametrize("name", ["everything", "open", "alone"])
async def test_a_spawn_whose_tools_have_no_group_to_add_to_is_refused(
    tmp_path: Path, name: str
) -> None:
    # The caller meant to limit the run, which tools alone does not do.
    provider = FakeProvider([])
    registry = registry_with_peek(tmp_path, provider)
    write_agent(tmp_path, name, AGENTS[name])
    result = await registry.dispatch(spawn_call(name=name, tools=["echo"]), CONTEXT)
    assert result.startswith(
        "error: tools adds to permission_groups, so name those too (pick from: readonly"
    )
    assert provider.calls == []


async def test_spawn_deny_tools_alone_narrow_a_file_with_groups(tmp_path: Path) -> None:
    assert await offered(tmp_path, name="everything", deny_tools=["echo", "mcp_*"]) == {
        "hidden",
        "peek",
        "finish",
    }


async def test_the_agent_file_caps_a_spawn_that_asks_for_more(tmp_path: Path) -> None:
    # The file admits echo and peek; the spawn asks for everything and hidden too.
    assert await offered(
        tmp_path, name="file", permission_groups=["full"], tools=["hidden"]
    ) == {"echo", "peek", "finish"}
    assert await offered(tmp_path, name="file", permission_groups=["readonly"]) == {
        "peek",
        "finish",
    }


async def test_a_file_whose_tools_stand_alone_gives_no_more_than_them(
    tmp_path: Path,
) -> None:
    assert await offered(tmp_path, name="alone", permission_groups=["full"]) == {
        "echo",
        "finish",
    }


async def test_a_file_whose_tools_stand_alone_needs_no_group_from_the_spawn(
    tmp_path: Path,
) -> None:
    assert await offered(tmp_path, name="alone") == {"echo", "finish"}
    assert await offered(tmp_path, name="alone", deny_tools=["echo"]) == {"finish"}


async def test_a_file_deny_holds_against_a_spawn_allow(tmp_path: Path) -> None:
    provider = FakeProvider([text_turn("ok")])
    registry = registry_with_peek(tmp_path, provider)
    write_agent(tmp_path, "nosh", "deny_tools: [echo]")
    await registry.dispatch(
        spawn_call(name="nosh", permission_groups=["readonly"], tools=["echo"]),
        CONTEXT,
    )
    assert {spec.name for spec in provider.tool_specs[0]} == {"peek", "finish"}


@pytest.mark.parametrize(
    ("arguments", "error"),
    [
        (
            {"permission_groups": ["full"], "tools": ["echo"], "deny_tools": ["echo"]},
            "error: echo in both allow and deny",
        ),
        (
            {"permission_groups": ["full"], "deny_tools": ["send_msg"]},
            "error: send_msg can't be denied",
        ),
        (
            {"permission_groups": ["ghost"]},
            "error: unknown permission group 'ghost' (pick from: ",
        ),
    ],
)
async def test_a_bad_spawn_filter_is_an_error_and_starts_no_run(
    tmp_path: Path, arguments: dict[str, object], error: str
) -> None:
    provider = FakeProvider([])
    registry = registry_with_peek(tmp_path, provider)
    write_agent(tmp_path, "open", "")
    result = await registry.dispatch(spawn_call(name="open", **arguments), CONTEXT)
    assert result.startswith(error)
    assert provider.calls == []


async def test_a_group_the_chat_has_off_tools_from_is_not_passable(
    tmp_path: Path,
) -> None:
    provider = FakeProvider([])
    registry = registry_with_peek(tmp_path, provider)
    write_agent(tmp_path, "open", "")
    SessionFiles(tmp_path / "chats").set_tools_off(
        CONTEXT.thread_key, {"echo": "owner"}
    )
    result = await registry.dispatch(
        spawn_call(name="open", permission_groups=["e"]), CONTEXT
    )
    assert result.startswith("error: this chat can't pass on permission group 'e'")
    assert provider.calls == []


@pytest.mark.parametrize(
    ("frontmatter", "reason"),
    [
        ("tools: [echo]\ndeny_tools: [echo]", "echo in both allow and deny"),
        ("deny_tools: ['send_*']", "send_msg can't be denied"),
        ("tool_profile: ghost", "unknown permission group 'ghost'"),
        ("permission_groups: [ghost]", "unknown permission group 'ghost'"),
        ("permission_groups: readonly", "permission_groups must be a list"),
        ("tools: echo", "tools must be a list"),
        ("deny_tools: 3", "deny_tools must be a list"),
        ("tool_profile: e\npermission_groups: [e]", "names both tool_profile"),
        ("tool_profile: readonly\ntools: ['*']", "names both tool_profile and tools"),
    ],
)
async def test_an_invalid_agent_file_is_named_with_its_reason(
    tmp_path: Path, frontmatter: str, reason: str
) -> None:
    provider = FakeProvider([])
    registry = registry_with_peek(tmp_path, provider)
    write_agent(tmp_path, "broken", frontmatter)
    result = await registry.dispatch(
        spawn_call(name="broken", permission_groups=["full"]), CONTEXT
    )
    assert result.startswith(f"error: agent 'broken' is invalid: {reason}")
    assert provider.calls == []


def test_agent_files_parse_permission_groups_and_lists(tmp_path: Path) -> None:
    definition = parsed(
        tmp_path, "permission_groups: [readonly, e]\ntools: [x]\ndeny_tools: [y]"
    )
    assert (definition.permission_groups, definition.tools, definition.deny_tools) == (
        ("readonly", "e"),
        ("x",),
        ("y",),
    )
    assert definition.invalid is None


def test_a_tool_profile_key_is_a_list_of_one_group(tmp_path: Path) -> None:
    definition = parsed(tmp_path, "tool_profile: readonly")
    assert definition.permission_groups == ("readonly",)
    assert definition.invalid is None


async def test_a_tool_profile_with_deny_tools_works_as_before(tmp_path: Path) -> None:
    provider = FakeProvider([text_turn("ok")])
    registry = registry_with_peek(tmp_path, provider)
    write_agent(tmp_path, "old", "tool_profile: no-echo\ndeny_tools: [mcp_*]")
    await registry.dispatch(spawn_call(name="old"), CONTEXT)
    offered = {spec.name for spec in provider.tool_specs[0]}
    assert offered == {"hidden", "peek", "finish"}


def test_tool_profile_and_tools_together_say_what_to_write(tmp_path: Path) -> None:
    # tools used to narrow the profile; it would now add to it.
    definition = parsed(tmp_path, "tool_profile: readonly\ntools: ['*']")
    assert definition.invalid == (
        "names both tool_profile and tools, and tools now adds to the groups; write "
        "permission_groups instead of tool_profile, plus tools or deny_tools"
    )


def test_tool_profile_and_permission_groups_together_are_invalid(
    tmp_path: Path,
) -> None:
    definition = parsed(tmp_path, "tool_profile: readonly\npermission_groups: [e]")
    assert definition.invalid == (
        "names both tool_profile and permission_groups; keep permission_groups"
    )


def test_spawn_spec_documents_the_permission_groups(tmp_path: Path) -> None:
    registry = spawn_registry(tmp_path, FakeProvider([]))
    spec = next(s for s in registry.specs() if s.name == "spawn_agent")
    properties = spec.parameters["properties"]
    assert {"permission_groups", "tools", "deny_tools"} <= set(properties)
    assert properties["permission_groups"]["type"] == "array"
    assert properties["tools"]["type"] == "array"
    assert "never gets more than this chat or its agent file allows" in spec.description
    assert "`tools` needs `permission_groups` named with it" in spec.description


async def test_filters_do_not_hide_an_unknown_tool_from_the_registry(
    tmp_path: Path,
) -> None:
    # A hallucinated name still reaches the registry's own refusal.
    call = ToolCall(id="c1", name="nope", arguments={})
    provider = FakeProvider(
        [[Completion(text="", tool_calls=(call,))], text_turn("ok")]
    )
    registry = registry_with_peek(tmp_path, provider)
    write_agent(tmp_path, "open", "tools: [echo]")
    await registry.dispatch(
        spawn_call(name="open", permission_groups=["full"]), CONTEXT
    )
    result = provider.calls[1][-1]["content"]
    assert "not allowed for this agent" not in result


async def test_a_spawn_list_that_is_not_a_list_is_an_error(tmp_path: Path) -> None:
    provider = FakeProvider([])
    registry = registry_with_peek(tmp_path, provider)
    write_agent(tmp_path, "open", "")
    result = await registry.dispatch(spawn_call(name="open", tools="echo"), CONTEXT)
    assert result.startswith(
        "error: permission_groups, tools and deny_tools must be lists"
    )
    assert provider.calls == []
