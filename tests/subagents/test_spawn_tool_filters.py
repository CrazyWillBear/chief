"""spawn_agent tool filters: profiles, file lists and spawn narrowing, end to end.

Each spawn runs through the real spawn tool, pool and FilteredTools; the
FakeProvider records the tool list the subagent was offered.
"""

from pathlib import Path

import pytest

from chief.config import ToolProfile
from chief.provider.base import Completion, ToolCall, ToolSpec
from chief.subagents import AgentRegistry
from chief.tools import Tool, ToolRegistry
from tests.fakes import FakeProvider, text_turn
from tests.subagents.test_skills_subagents import CONTEXT, spawn_call, spawn_registry

PROFILES = {"no-echo": ToolProfile(deny=("echo",)), "e": ToolProfile(allow=("e*",))}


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


async def offered(tmp_path: Path, name: str = "open", **arguments: object) -> set[str]:
    # A fresh instance per call, so one test may compare several spawns.
    root = tmp_path / str(len(list(tmp_path.iterdir())))
    root.mkdir()
    provider = FakeProvider([text_turn("ok")])
    registry = registry_with_peek(root, provider)
    write_agent(root, "open", "")
    write_agent(root, "file", "tool_profile: e\ntools: [echo, peek]\n")
    result = await registry.dispatch(spawn_call(name=name, **arguments), CONTEXT)
    assert result == "ok"
    return {spec.name for spec in provider.tool_specs[0]}


async def test_no_filters_offer_every_tool_but_spawn(tmp_path: Path) -> None:
    assert await offered(tmp_path) == {
        "echo",
        "hidden",
        "peek",
        "mcp_srv_find",
        "finish",
    }


async def test_a_spawn_readonly_profile_offers_the_read_only_specs(
    tmp_path: Path,
) -> None:
    assert await offered(tmp_path, tool_profile="readonly") == {"peek", "finish"}


async def test_a_spawn_config_profile_and_globs_apply(tmp_path: Path) -> None:
    assert await offered(tmp_path, tool_profile="no-echo", deny_tools=["mcp_*"]) == {
        "hidden",
        "peek",
        "finish",
    }
    assert await offered(tmp_path, tools=["mcp_*", "peek"]) == {
        "mcp_srv_find",
        "peek",
        "finish",
    }


async def test_the_agent_file_profile_and_lists_apply(tmp_path: Path) -> None:
    # Profile `e` admits e*, then the file's tools narrow to echo (peek is out).
    assert await offered(tmp_path, name="file") == {"echo", "finish"}


async def test_a_spawn_cannot_widen_the_agent_file(tmp_path: Path) -> None:
    # The file admits only echo; the spawn asks for hidden and peek too.
    assert await offered(tmp_path, name="file", tools=["hidden", "peek"]) == {"finish"}
    assert await offered(tmp_path, name="file", tool_profile="readonly") == {"finish"}


async def test_a_file_deny_holds_against_a_spawn_allow(tmp_path: Path) -> None:
    provider = FakeProvider([text_turn("ok")])
    registry = registry_with_peek(tmp_path, provider)
    write_agent(tmp_path, "nosh", "deny_tools: [echo]")
    await registry.dispatch(spawn_call(name="nosh", tools=["echo", "peek"]), CONTEXT)
    assert {spec.name for spec in provider.tool_specs[0]} == {"peek", "finish"}


@pytest.mark.parametrize(
    ("arguments", "error"),
    [
        (
            {"tools": ["echo"], "deny_tools": ["echo"]},
            "error: echo in both allow and deny",
        ),
        ({"deny_tools": ["send_msg"]}, "error: send_msg can't be denied"),
        ({"tool_profile": "ghost"}, "error: unknown tool_profile 'ghost'"),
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


@pytest.mark.parametrize(
    ("frontmatter", "reason"),
    [
        ("tools: [echo]\ndeny_tools: [echo]", "echo in both allow and deny"),
        ("deny_tools: ['send_*']", "send_msg can't be denied"),
        ("tool_profile: ghost", "unknown tool_profile 'ghost'"),
        ("tools: echo", "tools must be a list"),
        ("deny_tools: 3", "deny_tools must be a list"),
    ],
)
async def test_an_invalid_agent_file_is_named_with_its_reason(
    tmp_path: Path, frontmatter: str, reason: str
) -> None:
    provider = FakeProvider([])
    registry = registry_with_peek(tmp_path, provider)
    write_agent(tmp_path, "broken", frontmatter)
    result = await registry.dispatch(spawn_call(name="broken"), CONTEXT)
    assert result.startswith(f"error: agent 'broken' is invalid: {reason}")
    assert provider.calls == []


def test_agent_files_parse_the_profile_and_lists(tmp_path: Path) -> None:
    (tmp_path / "agents").mkdir()
    write_agent(tmp_path, "a", "tool_profile: readonly\ntools: [x]\ndeny_tools: [y]")
    definition = AgentRegistry(tmp_path / "agents").get("a")
    assert definition is not None
    assert (definition.tool_profile, definition.tools, definition.deny_tools) == (
        "readonly",
        ("x",),
        ("y",),
    )
    assert definition.invalid is None


def test_spawn_spec_documents_the_tool_filters(tmp_path: Path) -> None:
    registry = spawn_registry(tmp_path, FakeProvider([]))
    spec = next(s for s in registry.specs() if s.name == "spawn_agent")
    properties = spec.parameters["properties"]
    assert {"tool_profile", "tools", "deny_tools"} <= set(properties)
    assert properties["tools"]["type"] == "array"
    assert "only narrow" in spec.description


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
    await registry.dispatch(spawn_call(name="open"), CONTEXT)
    result = provider.calls[1][-1]["content"]
    assert "not allowed for this agent" not in result


async def test_a_spawn_list_that_is_not_a_list_is_an_error(tmp_path: Path) -> None:
    provider = FakeProvider([])
    registry = registry_with_peek(tmp_path, provider)
    write_agent(tmp_path, "open", "")
    result = await registry.dispatch(spawn_call(name="open", tools="echo"), CONTEXT)
    assert result.startswith("error: tools and deny_tools must be lists")
    assert provider.calls == []
