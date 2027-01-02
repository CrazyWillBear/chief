"""A subagent's tool filters, and the scope its gated tools run in.

``resolve_tool_filter`` turns permission groups plus allow and deny globs into a
predicate over a ``ToolSpec``. A tool is refused when a deny glob matches it. Else,
with groups named, it is admitted when one of them admits it or an allow glob
matches it; a group admits what its own allow globs match (empty meaning all) less
its own deny, and ``readonly`` admits the specs flagged ``read_only``. With no group
named, the allow globs narrow to what they match (empty meaning all). The predicate
reads a ``ToolSpec`` when the filter runs, so tools registered late (MCP) are
classified too; they carry no ``read_only`` flag, so ``readonly`` leaves them out.
It reads the groups at each call as well, so a changed group counts at once, and one
that was deleted admits nothing. ``FilteredTools`` holds a subagent to the tools it
started with, so such a change only takes tools away.
"""

from collections.abc import Callable, Mapping, Sequence

from chief.config import ToolProfile
from chief.config.coerce import READONLY, list_problem
from chief.provider.base import ToolCall, ToolSpec
from chief.subagents.definition import AgentDef
from chief.tools import FilteredDispatcher, ToolContext, ToolDispatcher
from chief.tools.registry import group_admits, matches

ToolFilter = Callable[[ToolSpec], bool]


class ToolFilterError(ValueError):
    """An allow/deny conflict, an unknown permission group, or a denied ``send_msg``."""


SUBAGENT_NEVER = frozenset(
    {
        "spawn_agent",
        "restart",
        "reload",
        "update",
        "squad",
        "group_chat",
        "squad_task",
        "finish",
        "text_owner",
        "reply",
        "chat_setup",
        # A subagent has no Soul, and its parent suggests changes.
        "suggest_change",
        "suggest_agent",
    }
)


class FilteredTools(FilteredDispatcher):
    """A ToolDispatcher restricted by layered filters (spawn always excluded).

    A tool must pass every layer — an agent file's filter, then a spawn's — so
    a later layer can only narrow. For a detached subagent, ``send_msg`` is
    always allowed (else a filtered agent could never reach its parent) and
    ``SUBAGENT_NEVER`` never is: no turn boundary would fire a restart's exec,
    a squad belongs to its sessions, and only a session's own turn texts the owner,
    replies in its chat or sets up a chat with others. It also never gets a tool it
    did not have when this was made, whatever its chat or its groups offer later.
    """

    refusal = "error: tool '{name}' not allowed for this agent"

    def __init__(
        self,
        inner: ToolDispatcher,
        admits: Sequence[ToolFilter] = (),
        subagent: bool = False,
    ) -> None:
        """Restrict a dispatcher to what every filter admits.

        Args:
            inner: The dispatcher being filtered.
            admits: The filter layers; none admits every tool.
            subagent: True for a detached subagent, which always gets
                ``send_msg`` and never a tool in ``SUBAGENT_NEVER``, nor one it
                does not have now.
        """
        super().__init__(inner)
        self._admits = tuple(admits)
        self._always = frozenset({"send_msg"}) if subagent else frozenset()
        self._never = SUBAGENT_NEVER if subagent else frozenset({"spawn_agent"})
        self._had: frozenset[str] | None = None
        if subagent:
            self._had = frozenset(spec.name for spec in self.specs())

    def allowed(self, name: str) -> bool:
        """Whether every filter layer admits a tool.

        Args:
            name: The tool's name.

        Returns:
            False for a never-tool, one a layer refuses or one a subagent did not
            start with. A name with no registered spec passes, for the inner
            dispatcher to refuse.
        """
        if name in self._never:
            return False
        spec = next((s for s in self._inner.specs() if s.name == name), None)
        if spec is None:
            return True
        if self._had is not None and name not in self._had:
            return False
        return name in self._always or all(admits(spec) for admits in self._admits)


def resolve_tool_filter(
    groups: Sequence[str],
    allow: Sequence[str],
    deny: Sequence[str],
    lists: Mapping[str, ToolProfile],
    servers: Mapping[str, str] | None = None,
    *,
    tell_known: bool = True,
) -> ToolFilter:
    """Build the predicate for one layer: permission groups plus allow and deny globs.

    Args:
        groups: The permission groups named; they add up. Empty names none.
        allow: Globs. With groups, they add single tools to them; without, they
            narrow to the tools they match (empty matches all).
        deny: Globs that take tools away, whatever the groups admit.
        lists: The permission groups by name (live), validated (``readonly`` is
            built in).
        servers: Each MCP tool's server name (live), for ``server:`` entries.
        tell_known: Whether the error for an unknown group names every group.

    Returns:
        Whether a tool spec is admitted.

    Raises:
        ToolFilterError: For an allow/deny conflict, an unknown group, or a deny
            of ``send_msg``.
    """
    if problem := list_problem(allow, deny):
        raise ToolFilterError(problem)
    known = [READONLY, *lists]
    if unknown := next((g for g in groups if g not in known), None):
        there_are = f" (known: {', '.join(known)})" if tell_known else ""
        raise ToolFilterError(f"unknown permission group '{unknown}'{there_are}")
    allow, deny = tuple(allow), tuple(deny)

    def admits(spec: ToolSpec) -> bool:
        if matches(spec.name, deny, servers):
            return False
        if not groups:
            return not allow or matches(spec.name, allow, servers)
        return matches(spec.name, allow, servers) or any(
            _in_group(spec, group, lists, servers) for group in groups
        )

    return admits


def run_problem(
    definition: AgentDef,
    lists: Mapping[str, ToolProfile],
    *,
    tell_known: bool = True,
) -> str:
    """Say why a spawn of this definition would be refused in any chat, or "".

    Args:
        definition: The agent.
        lists: The permission groups by name.
        tell_known: Whether the error for an unknown group names every group.
    """
    if definition.invalid:
        return definition.invalid
    try:
        resolve_tool_filter(
            definition.permission_groups,
            definition.tools,
            definition.deny_tools,
            lists,
            tell_known=tell_known,
        )
    except ToolFilterError as error:
        return str(error)
    return ""


def _in_group(
    spec: ToolSpec,
    group: str,
    lists: Mapping[str, ToolProfile],
    servers: Mapping[str, str] | None,
) -> bool:
    """Whether one permission group admits a spec, its own deny counted."""
    if group == READONLY:
        return spec.read_only
    named = lists.get(group)
    if named is None:  # deleted since the filter was made
        return False
    return group_admits(spec.name, named.subagent_allow, named.deny, servers)


#: Native tools that know a subagent's call from its parent's.
_WANT_RUN = frozenset(
    {
        "send_msg",
        "shell",
        "approval_result",
        "read_file",
        "write_file",
        "edit_file",
    }
)


class SubagentScope:
    """The registry under a subagent's gate.

    The gate uses the run's context (parent + run id) for cards and audit; only
    ``send_msg``, ``shell`` (which gives subagents a shell apart from their
    parent's, in the parent's worktree), ``approval_result`` (a subagent reads its
    parent's card outcomes), the file tools (held to the folder of a parent chat
    with other people) and MCP tools (an opted-in server must see the parent's
    session) receive it. Other native tools run context-free: a
    subagent must not switch its parent's model, or schedule as it. Only a network
    grant crosses to them, as the directory alone.
    """

    def __init__(self, inner: ToolDispatcher) -> None:
        """Wrap a registry for a subagent run.

        Args:
            inner: The shared tool registry.
        """
        self._inner = inner

    def specs(self) -> list[ToolSpec]:
        """List the underlying registry's tool specs.

        Returns:
            The specs of every registered tool.
        """
        return self._inner.specs()

    async def dispatch(self, call: ToolCall, context: ToolContext | None = None) -> str:
        """Run a tool call, passing the whole context only to the tools that need it.

        Args:
            call: The tool call the model made.
            context: The run's context; for every other tool dropped, or cut
                down to its network grant.

        Returns:
            The tool's result.
        """
        if call.name not in _WANT_RUN and not call.name.startswith("mcp_"):
            cwd = None if context is None else context.network_cwd
            context = None if cwd is None else ToolContext("", "", network_cwd=cwd)
        return await self._inner.dispatch(call, context)
