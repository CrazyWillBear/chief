"""The permission groups a chat can pass on to the subagents it spawns.

A chat passes on a group when it is offered what the group admits: ``readonly`` and
``full`` always, a list the chat names (a tool the chat has since taken away is
still left out of the subagent by its live filter), and, in a chat of the owner's
alone, any other list whose every tool the chat is offered now, MCP visibility
included. A group's ``permissions`` pass
nothing on: a subagent may read what its chat may. This is asked at the spawn alone;
``FilteredTools`` then reads the chat and the groups at each call.
"""

from collections.abc import Callable, Mapping, Sequence
from functools import partial

from chief.agent.group_compare import names_tool
from chief.agent.mcp_globs import McpGlobs, mcp_hidden, mcp_offered
from chief.agent.tool_sets import ToolSets
from chief.config.coerce import READONLY
from chief.config.schema import FULL, ToolProfile
from chief.provider.base import ToolSpec
from chief.subagents.tool_filter import SUBAGENT_NEVER, ToolFilter, resolve_tool_filter
from chief.tools import ToolContext, matches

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
        self,
        context: ToolContext,
        groups: Sequence[str],
        allow: Sequence[str],
        deny: Sequence[str],
    ) -> ToolFilter:
        """Build one filter layer of a spawn's tools (see ``resolve_tool_filter``).

        Args:
            context: The chat the spawn is made in.
            groups: The permission groups named.
            allow: Single-tool globs added to the groups.
            deny: Globs that take tools away.

        Raises:
            ToolFilterError: For an invalid group, list or glob. Only a chat of the
                owner's alone is told every group's name.
        """
        return resolve_tool_filter(
            groups,
            allow,
            deny,
            self._tool_sets.lists,
            self._servers,
            tell_known=not self._other_people(context),
        )

    def names(self, context: ToolContext) -> list[str]:
        """The permission groups a chat can pass on: ``readonly``, then sorted.

        A chat with other people in it is told only of its own groups besides
        ``readonly`` and ``full``, since the rest are the owner's business.

        Args:
            context: The chat the spawn is made in.
        """
        other = self._other_people(context)
        chosen = self._tool_sets.chosen(context.thread_key, other_people=other)
        usable = set(chosen) - set(
            self._tool_sets.skipped(context.thread_key, other_people=other)
        )
        offered = self._offered(context)
        return [
            name
            for name in [READONLY, *sorted({*self._tool_sets.lists} - {READONLY})]
            if name in (READONLY, FULL)
            or name in usable
            or (not other and self._offered_in_full(name, context, offered))
        ]

    def describe(self, context: ToolContext) -> str:
        """The lines a spawn_agent description gives for the groups a chat can pass on.

        Args:
            context: The chat the spawn is made in.
        """
        offered = self._offered(context)
        lines = [f"- {n}: {self._summary(n, offered)}" for n in self.names(context)]
        return "Permission groups you can pass on:\n" + "\n".join(lines)

    def problem(
        self,
        context: ToolContext,
        asked: Sequence[str],
        tools: Sequence[str],
        own: Sequence[str] = (),
    ) -> str | None:
        """Why a spawn's permission groups can't be given, or None when they can.

        Args:
            context: The chat the spawn is made in.
            asked: The groups the spawn names.
            tools: The single tools it adds to them.
            own: The agent file's groups, which a spawn may name too.
        """
        names = self.names(context)
        pick = f"(pick from: {', '.join(names)})"
        if not asked:
            if tools:
                return f"tools adds to permission_groups, so name those too {pick}"
            return None
        for group in asked:
            if group in names or group in own:
                continue
            # With other people, a group that exists reads like one that doesn't.
            if group in self._tool_sets.lists or self._other_people(context):
                return f"this chat can't pass on permission group '{group}' {pick}"
            return f"unknown permission group '{group}' {pick}"
        return None

    def beyond(
        self,
        context: ToolContext,
        admits: Sequence[ToolFilter],
        groups: Sequence[str],
        tools: Sequence[str],
    ) -> list[str]:
        """The tools an agent's run would have that the chat isn't offered, sorted.

        As for a chat, a tool of an ``opt_in`` MCP server is had only when a group
        or a single tool names it or its server, never through ``*``. A tool hidden
        from the chat is left out, as the run can't use it.

        Args:
            context: The chat the spawn is made in.
            admits: The spawn's filter layers.
            groups: The agent file's permission groups.
            tools: The agent file's single tools.
        """
        offered = self._offered(context)
        globs, servers = self._mcp(), self._servers or {}
        opt_in, hidden = globs.opt_in, globs.hidden(context.thread_key)
        lists = [self._tool_sets.lists[g] for g in groups if g in self._tool_sets.lists]
        lists.append(ToolProfile(allow=tuple(tools)))
        return sorted(
            spec.name
            for spec in self._specs()
            if spec.name not in SUBAGENT_NEVER
            and spec.name not in offered
            and not mcp_hidden(spec.name, globs.registered, hidden)
            and all(layer(spec) for layer in admits)
            and (
                spec.name not in opt_in
                or any(names_tool(entry, spec.name, servers) for entry in lists)
            )
        )

    def outside(
        self, context: ToolContext, globs: Sequence[str], agent: ToolFilter | None
    ) -> str | None:
        """The first glob whose tools neither the chat nor the agent has, if any.

        A glob that matches no tool at all is let be.

        Args:
            context: The chat the spawn is made in.
            globs: The single tools a spawn names.
            agent: What the agent file admits; None when it names nothing.
        """
        offered = self._offered(context)
        for glob in globs:
            named = [
                spec
                for spec in self._specs()
                if spec.name not in SUBAGENT_NEVER
                and matches(spec.name, (glob,), self._servers)
            ]
            if named and not any(
                s.name in offered or (agent is not None and agent(s)) for s in named
            ):
                return glob
        return None

    def _other_people(self, context: ToolContext) -> bool:
        """Whether the chat reaches anyone but the owner."""
        return not self._audience(context.channel, context.thread_key)

    def _offered(self, context: ToolContext) -> set[str]:
        """The tools the chat is offered now that a subagent may have."""
        other, thread = self._other_people(context), context.thread_key
        globs = self._mcp()
        return {
            spec.name
            for spec in self._specs()
            if spec.name not in SUBAGENT_NEVER
            and self._tool_sets.admits(thread, spec.name, other_people=other)
            and mcp_offered(
                spec.name,
                opt_in=globs.opt_in,
                registered=globs.registered,
                shown=globs.shown(thread),
                hidden=globs.hidden(thread),
                named=partial(self._tool_sets.names_tool, thread, other_people=other),
            )
        }

    def _offered_in_full(
        self, name: str, context: ToolContext, offered: set[str]
    ) -> bool:
        """Whether the chat is offered every tool a list admits, and there is one."""
        admits = self.layer(context, [name], (), ())
        admitted = {spec.name for spec in self._specs() if admits(spec)}
        admitted -= SUBAGENT_NEVER
        return bool(admitted) and admitted <= offered

    def _summary(self, name: str, offered: set[str]) -> str:
        """What a group admits, in words: its names, then what it leaves out.

        An entry that stands for no tool the chat is offered is left out, as the chat
        may not know of a hidden one.
        """
        if name == READONLY:
            return "this chat's read-only tools"

        def told(entries: Sequence[str]) -> list[str]:
            return [
                entry
                for entry in entries
                if any(matches(tool, (entry,), self._servers) for tool in offered)
            ]

        profile: ToolProfile = self._tool_sets.lists[name]
        if "*" in profile.subagent_allow:
            text = "everything this chat has" if name == FULL else "every tool"
        else:
            allowed = told(profile.subagent_allow)
            text = ", ".join(allowed[:_LISTED]) or "nothing a subagent may use"
            if len(allowed) > _LISTED:
                text += f" and {len(allowed) - _LISTED} more"
        if denied := told(profile.deny):
            text += f" except {', '.join(denied)}"
            kept = [
                entry
                for entry in told(profile.allow)
                if f"server:{(self._servers or {}).get(entry)}" in denied
            ]
            if kept and "*" in profile.allow:
                text += f", but with {', '.join(kept)}"
        return text
