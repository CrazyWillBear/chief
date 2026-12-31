"""The permission groups a chat can pass on to the subagents it spawns.

A chat passes on a group when it is offered what the group admits: ``readonly`` and
``full`` always, a list the chat names (a tool the chat has since taken away is
still left out of the subagent by its live filter), and any other list whose every
tool the chat is offered now, MCP visibility included. A group's ``permissions`` pass
nothing on: a subagent may read what its chat may. This is asked at the spawn alone;
``FilteredTools`` then reads the chat and the groups at each call.
"""

from collections.abc import Callable, Mapping, Sequence

from chief.agent.mcp_globs import McpGlobs, mcp_offered
from chief.agent.tool_sets import ToolSets
from chief.config.coerce import READONLY
from chief.config.schema import FULL, ToolProfile
from chief.provider.base import ToolSpec
from chief.subagents.tool_filter import SUBAGENT_NEVER, ToolFilter, resolve_tool_filter
from chief.tools import ToolContext

# How many tool names a group's line in the spawn description names before "and N more".
_LISTED = 8


class PassableGroups:
    """Which permission groups a chat can pass on, and what each of them says."""

    def __init__(
        self,
        tool_sets: ToolSets,
        specs: Callable[[], list[ToolSpec]],
        audience: Callable[[str, str], bool],
        mcp: Callable[[], McpGlobs],
        servers: Mapping[str, str] | None = None,
    ) -> None:
        """Create the answerer over a chat's tool offer.

        Args:
            tool_sets: Answers which tools a chat is offered, and its lists.
            specs: The registered tools' specs, read at each answer.
            audience: Whether ``(channel, thread)`` is the owner's audience alone.
            mcp: The live MCP visibility globs.
            servers: Each MCP tool's server name (live), for ``server:`` entries.
        """
        self._tool_sets = tool_sets
        self._specs = specs
        self._audience = audience
        self._mcp = mcp
        self._servers = servers

    def layer(
        self, groups: Sequence[str], allow: Sequence[str], deny: Sequence[str]
    ) -> ToolFilter:
        """Build one filter layer of a spawn's tools (see ``resolve_tool_filter``).

        Args:
            groups: The permission groups named.
            allow: Single-tool globs added to the groups.
            deny: Globs that take tools away.

        Raises:
            ToolFilterError: For an invalid group, list or glob.
        """
        return resolve_tool_filter(
            groups, allow, deny, self._tool_sets.lists, self._servers
        )

    def names(self, context: ToolContext) -> list[str]:
        """The permission groups a chat can pass on: ``readonly``, then sorted.

        Args:
            context: The chat the spawn is made in.
        """
        other = not self._audience(context.channel, context.thread_key)
        chosen = self._tool_sets.chosen(context.thread_key, other_people=other)
        usable = set(chosen) - set(
            self._tool_sets.skipped(context.thread_key, other_people=other)
        )
        return [
            name
            for name in [READONLY, *sorted({*self._tool_sets.lists} - {READONLY})]
            if name in (READONLY, FULL)
            or name in usable
            or self._offered_in_full(name, context, other_people=other)
        ]

    def describe(self, context: ToolContext) -> str:
        """The lines a spawn_agent description gives for the groups a chat can pass on.

        Args:
            context: The chat the spawn is made in.
        """
        lines = [f"- {name}: {self._summary(name)}" for name in self.names(context)]
        return "Permission groups you can pass on:\n" + "\n".join(lines)

    def problem(
        self, context: ToolContext, asked: Sequence[str], file_sets: bool
    ) -> str | None:
        """Why a spawn's permission groups can't be given, or None when they can.

        Args:
            context: The chat the spawn is made in.
            asked: The groups the spawn names.
            file_sets: Whether the agent file names groups of its own.
        """
        names = self.names(context)
        pick = ", ".join(names)
        if not asked:
            if file_sets:
                return None
            return f"name permission_groups for this subagent (pick from: {pick})"
        for group in asked:
            if group != READONLY and group not in self._tool_sets.lists:
                return f"unknown permission group '{group}' (pick from: {pick})"
            if group not in names:
                return (
                    f"this chat can't pass on permission group '{group}' "
                    f"(pick from: {pick})"
                )
        return None

    def _offered_in_full(
        self, name: str, context: ToolContext, *, other_people: bool
    ) -> bool:
        """Whether the chat is offered every tool a list admits, and there is one."""
        admits = self.layer([name], (), ())
        admitted = [
            spec
            for spec in self._specs()
            if spec.name not in SUBAGENT_NEVER and admits(spec)
        ]
        globs = self._mcp()
        thread = context.thread_key
        return bool(admitted) and all(
            self._tool_sets.admits(thread, spec.name, other_people=other_people)
            and mcp_offered(
                spec.name,
                opt_in=globs.opt_in,
                registered=globs.registered,
                shown=globs.shown(thread),
                hidden=globs.hidden(thread),
            )
            for spec in admitted
        )

    def _summary(self, name: str) -> str:
        """What a group admits, in words: its names, then what it leaves out."""
        if name == FULL:
            return "everything this chat has"
        if name == READONLY:
            return "this chat's read-only tools"
        profile: ToolProfile = self._tool_sets.lists[name]
        if not profile.allow:
            text = "every tool"
        else:
            allowed = [tool for tool in profile.allow if tool not in SUBAGENT_NEVER]
            text = ", ".join(allowed[:_LISTED]) or "nothing a subagent may use"
            if len(allowed) > _LISTED:
                text += f" and {len(allowed) - _LISTED} more"
        if profile.deny:
            text += f" except {', '.join(profile.deny)}"
        return text
