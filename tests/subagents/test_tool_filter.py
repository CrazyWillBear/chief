"""resolve_tool_filter: permission groups, globbed allow/deny lists and their errors."""

import pytest

from chief.config import ToolProfile
from chief.permissions import Permissions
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
    "docs": ToolProfile(allow=("read_*", "mcp_docs_*", "shell"), deny=("shell",)),
    "wide": ToolProfile(deny=("shell",)),
    "shells": ToolProfile(allow=("shell",)),
    "online": ToolProfile(permissions=Permissions(internet="yes")),
    "wide-online": ToolProfile(
        deny=("shell",), permissions=Permissions(internet="yes")
    ),
}


def admitted(
    groups: list[str], allow: tuple[str, ...] = (), deny: tuple[str, ...] = ()
) -> set[str]:
    admits = resolve_tool_filter(groups, allow, deny, PROFILES)
    return {s.name for s in SPECS if admits(s)}


def test_no_groups_and_no_lists_admit_every_tool() -> None:
    assert admitted([]) == {s.name for s in SPECS}


def test_allow_and_deny_globs_narrow_when_no_group_is_named() -> None:
    assert admitted([], allow=("mcp_*", "shell")) == {
        "mcp_docs_search",
        "mcp_mail_send",
        "shell",
    }
    assert admitted([], allow=("mcp_*",), deny=("*_send",)) == {"mcp_docs_search"}
    assert "write_file" not in admitted([], deny=("write_*",))


def test_readonly_is_the_specs_flagged_read_only_and_excludes_mcp() -> None:
    assert admitted(["readonly"]) == {"read_file", "load_skill"}


def test_allow_adds_single_tools_on_top_of_the_groups() -> None:
    assert admitted(["readonly"], allow=("mcp_*",)) == {
        "read_file",
        "load_skill",
        "mcp_docs_search",
        "mcp_mail_send",
    }


def test_two_groups_add_up() -> None:
    assert admitted(["readonly", "docs"]) == {
        "read_file",
        "load_skill",
        "mcp_docs_search",
    }


def test_deny_removes_after_the_union() -> None:
    assert admitted(["readonly", "docs"], deny=("read_*",)) == {
        "load_skill",
        "mcp_docs_search",
    }


def test_a_groups_own_deny_counts_only_inside_that_group() -> None:
    # `wide` denies shell, but `shells` admits it, so the union keeps it.
    assert "shell" in admitted(["wide", "shells"])
    assert "shell" not in admitted(["wide"])


def test_a_deny_only_group_means_every_other_tool() -> None:
    assert admitted(["wide"]) == {s.name for s in SPECS} - {"shell"}


def test_a_group_with_nothing_but_permissions_gives_no_tool() -> None:
    assert admitted(["online"]) == set()
    assert admitted(["readonly", "online"]) == admitted(["readonly"])
    assert admitted(["wide-online"]) == admitted(["wide"])


def test_a_config_profile_applies_its_own_allow_and_deny() -> None:
    assert admitted(["docs"]) == {"read_file", "mcp_docs_search"}
    assert admitted(["docs"], deny=("mcp_*",)) == {"read_file"}


def test_a_server_entry_matches_that_servers_tools() -> None:
    servers = {"mcp_docs_search": "docs", "mcp_mail_send": "mail"}
    profiles = {"no-mail": ToolProfile(deny=("server:mail",))}
    named = resolve_tool_filter(["no-mail"], (), (), profiles, servers)
    listed = resolve_tool_filter([], ("server:docs",), (), {}, servers)
    assert {s.name for s in SPECS} - {s.name for s in SPECS if named(s)} == {
        "mcp_mail_send"
    }
    assert [s.name for s in SPECS if listed(s)] == ["mcp_docs_search"]


@pytest.mark.parametrize(
    ("groups", "allow", "deny", "match"),
    [
        ([], ("shell", "read_*"), ("read_*",), "read_\\* in both allow and deny"),
        ([], (), ("send_msg",), "send_msg can't be denied"),
        (["readonly"], (), ("send_*",), "send_msg can't be denied"),
        (
            ["docs", "nope"],
            (),
            (),
            "unknown permission group 'nope' \\(known: readonly, docs, wide, shells, ",
        ),
    ],
)
def test_conflicts_unknown_groups_and_a_send_msg_deny_raise(
    groups: list[str], allow: tuple[str, ...], deny: tuple[str, ...], match: str
) -> None:
    with pytest.raises(ToolFilterError, match=match):
        resolve_tool_filter(groups, allow, deny, PROFILES)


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
            spec("chat_setup"),
            spec("read_file", read_only=True),
        ]

    async def dispatch(self, call: ToolCall, context: object = None) -> str:
        self.ran.append(call.name)
        return "ran"


@pytest.mark.parametrize(
    "name", ["squad", "group_chat", "squad_task", "text_owner", "reply", "chat_setup"]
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


async def _run() -> str:
    return "ran"


def test_a_note_is_read_into_its_tools_description_at_each_listing() -> None:
    registry = ToolRegistry()
    described = ToolSpec(name="spawn_agent", description="Run it.", parameters={})
    registry.register(Tool(spec=described, handler=_run))
    notes = ["first"]
    scope = OfferScope(registry, {}, notes={"spawn_agent": lambda: notes[0]})
    assert [s.description for s in scope.specs()] == ["Run it. first"]
    notes[0] = "second"
    assert [s.description for s in scope.specs()] == ["Run it. second"]
