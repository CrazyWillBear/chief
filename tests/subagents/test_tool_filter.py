"""resolve_tool_filter: profiles, globbed allow/deny lists and their errors."""

import pytest

from chief.config import ToolProfile
from chief.provider.base import ToolCall, ToolSpec
from chief.subagents.tool_filter import (
    FilteredTools,
    SubagentScope,
    ToolFilterError,
    resolve_tool_filter,
)
from chief.tools import OfferScope, Tool, ToolRegistry


def spec(name: str, read_only: bool = False) -> ToolSpec:
    return ToolSpec(name=name, description="", parameters={}, read_only=read_only)


SPECS = [
    spec("read_file", read_only=True),
    spec("load_skill", read_only=True),
    spec("write_file"),
    spec("shell"),
    spec("send_msg"),
    spec("mcp_docs_search"),
    spec("mcp_mail_send"),
]
PROFILES = {
    "docs": ToolProfile(allow=("read_*", "mcp_docs_*", "shell"), deny=("shell",))
}


def admitted(
    profile: str | None, allow: tuple[str, ...] = (), deny: tuple[str, ...] = ()
) -> set[str]:
    admits = resolve_tool_filter(profile, allow, deny, PROFILES)
    return {s.name for s in SPECS if admits(s)}


def test_empty_lists_and_no_profile_admit_every_tool() -> None:
    assert admitted(None) == {s.name for s in SPECS}
    assert admitted("") == {s.name for s in SPECS}


def test_allow_and_deny_globs() -> None:
    assert admitted(None, allow=("mcp_*", "shell")) == {
        "mcp_docs_search",
        "mcp_mail_send",
        "shell",
    }
    assert admitted(None, allow=("mcp_*",), deny=("*_send",)) == {"mcp_docs_search"}
    assert "write_file" not in admitted(None, deny=("write_*",))


def test_readonly_is_the_specs_flagged_read_only_and_excludes_mcp() -> None:
    assert admitted("readonly") == {"read_file", "load_skill"}
    # Lists only narrow the profile: an allowlisted MCP tool stays out of readonly.
    assert admitted("readonly", allow=("mcp_*", "read_file")) == {"read_file"}


def test_a_config_profile_applies_its_allow_and_deny_then_the_lists() -> None:
    assert admitted("docs") == {"read_file", "mcp_docs_search"}
    assert admitted("docs", deny=("mcp_*",)) == {"read_file"}


def test_a_server_entry_matches_that_servers_tools() -> None:
    servers = {"mcp_docs_search": "docs", "mcp_mail_send": "mail"}
    profiles = {"no-mail": ToolProfile(deny=("server:mail",))}
    named = resolve_tool_filter("no-mail", (), (), profiles, servers)
    listed = resolve_tool_filter(None, ("server:docs",), (), {}, servers)
    assert {s.name for s in SPECS} - {s.name for s in SPECS if named(s)} == {
        "mcp_mail_send"
    }
    assert [s.name for s in SPECS if listed(s)] == ["mcp_docs_search"]


@pytest.mark.parametrize(
    ("profile", "allow", "deny", "match"),
    [
        (None, ("shell", "read_*"), ("read_*",), "read_\\* in both allow and deny"),
        (None, (), ("send_msg",), "send_msg can't be denied"),
        ("readonly", (), ("send_*",), "send_msg can't be denied"),
        ("nope", (), (), "unknown tool_profile 'nope' \\(known: readonly, docs\\)"),
    ],
)
def test_conflicts_unknown_profiles_and_a_send_msg_deny_raise(
    profile: str | None, allow: tuple[str, ...], deny: tuple[str, ...], match: str
) -> None:
    with pytest.raises(ToolFilterError, match=match):
        resolve_tool_filter(profile, allow, deny, PROFILES)


class Inner:
    """A dispatcher that offers a session's own tools and records what runs."""

    def __init__(self) -> None:
        self.ran: list[str] = []

    def specs(self) -> list[ToolSpec]:
        return [
            spec("squad"),
            spec("group_chat"),
            spec("squad_task"),
            spec("text_owner"),
            spec("reply"),
            spec("read_file", read_only=True),
        ]

    async def dispatch(self, call: ToolCall, context: object = None) -> str:
        self.ran.append(call.name)
        return "ran"


@pytest.mark.parametrize(
    "name", ["squad", "group_chat", "squad_task", "text_owner", "reply"]
)
async def test_a_subagent_is_never_offered_or_allowed_its_sessions_own_tools(
    name: str,
) -> None:
    inner = Inner()
    assert name in [s.name for s in FilteredTools(inner).specs()]
    subagent = FilteredTools(inner, subagent=True)
    assert [s.name for s in subagent.specs()] == ["read_file"]
    refused = await subagent.dispatch(ToolCall(id="1", name=name, arguments={}))
    assert "not allowed" in refused
    assert inner.ran == []


async def test_a_subagent_never_gets_a_tool_its_parent_lacks() -> None:
    async def run() -> str:
        return "ran"

    registry = ToolRegistry()
    for name in ("read_file", "shell"):
        registry.register(Tool(spec=spec(name), handler=run))
    subagent = SubagentScope(OfferScope(registry, {}, lambda name: name == "read_file"))
    assert [s.name for s in subagent.specs()] == ["read_file"]
    refused = await subagent.dispatch(ToolCall(id="1", name="shell", arguments={}))
    assert refused == "error: tool 'shell' is not available here"
