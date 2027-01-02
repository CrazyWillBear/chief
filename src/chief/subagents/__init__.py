"""Subagents: named agent definitions, their tool filter, and the spawn tool.

A definition is a markdown file in the agents dir (YAML frontmatter: name,
description, optional permission_groups, tools and deny_tools globs, model and
effort; body: its system prompt). What the file grants caps the run, and a
spawn's own groups and tools only narrow it (``chief.subagents.tool_filter``).
A file with neither groups nor ``tools`` caps nothing: same as the chat.
Only the file can ask for more than the spawning chat has, and such a spawn needs
the owner's card (``SpawnChecks.card``): its run gets just what the card listed,
and each later message from its parent needs that card too.
A spawn with no ``name`` runs ``DEFAULT_AGENT``, the seeded ``general``. A spawn
starts a detached run (``chief.subagents.pool``) that talks to its
parent over ``send_msg``; ``wait=true`` keeps the old blocking form. Subagents
can never spawn further subagents.
"""

import logging
from collections.abc import Callable, Sequence, Set
from copy import copy
from dataclasses import dataclass, replace
from functools import partial
from pathlib import Path
from typing import TYPE_CHECKING

from chief import frontmatter
from chief.agent.timestamps import STAMP_NOTE
from chief.gate import OwnerCard
from chief.peers.envelope import is_reply_id
from chief.private_file import write_private
from chief.provider.base import ToolCall, ToolSpec
from chief.provider.markers import MARKERS_NOTE, TURN_END_NOTE
from chief.provider.model_names import UnknownModelError
from chief.recipients import recipients_of
from chief.subagents.definition import (
    AgentDef,
    DefinitionError,
    are_names,
    read_definition,
    with_values,
)
from chief.subagents.tool_filter import (
    SUBAGENT_NEVER,
    FilteredTools,
    SubagentScope,
    ToolFilter,
    ToolFilterError,
)
from chief.tools import Tool, ToolContext, ToolRegistry
from chief.tools.nofollow import read_no_link

__all__ = [
    "DEFAULT_AGENT",
    "PREAMBLE",
    "SUBAGENT_NEVER",
    "AgentDef",
    "AgentRegistry",
    "FilteredTools",
    "SpawnChecks",
    "SubagentScope",
    "register_spawn_tool",
]

if TYPE_CHECKING:  # the pool imports this module's AgentDef
    from chief.subagents.passable import PassableGroups
    from chief.subagents.pool import SubagentPool
    from chief.subagents.run import SubagentRun

logger = logging.getLogger(__name__)

# Prepended to every definition's prompt (PRD #308): runs are detached, and
# messaging is for questions and blockers, never status chatter. A subagent
# never sees the main agent's prompt, so it is told about the stamp here.
PREAMBLE = (
    "You are a subagent: you run detached from the session that spawned you "
    "(your parent), which carries on with its own work meanwhile. Use "
    "`send_msg` (to your parent, the default) only to ask a question you "
    "can't answer yourself or to report a blocker — never for status updates "
    "or acknowledgements. If you never message your parent, your final reply "
    "is your result. Once you have messaged your parent, you must call "
    "`finish(result)` when you are done; ending a reply without it leaves you "
    "waiting for the parent's answer. "
    + TURN_END_NOTE
    + " "
    + MARKERS_NOTE
    + " "
    + STAMP_NOTE
)

#: The definition a spawn with no ``name`` runs; seeded from ``core-agents/``.
DEFAULT_AGENT = "general"

# The rule the card of a spawn with more permissions than its chat is recorded under.
_ELEVATED_RULE = "elevated_agent"
_ELEVATED_REASON = "this agent has permissions this chat doesn't have"
_FOLLOW_UP_REASON = (
    "this message gives more work to an agent with permissions this chat doesn't have"
)
# The spawn arguments that decide what a run may do and whether it can start.
_CHECKED_ARGUMENTS = ("name", "model", "permission_groups", "tools", "deny_tools")


class AgentRegistry:
    """Scans the agents dir for definitions."""

    def __init__(self, root: Path) -> None:
        """Point the registry at an agents directory.

        Args:
            root: Directory holding the ``*.md`` definitions.
        """
        self._root = root

    def scan(self) -> list[AgentDef]:
        """Parse every definition file in the directory.

        Returns:
            The definitions, sorted by file name; a file that cannot be read or
            has no valid frontmatter is skipped with a warning.
        """
        files = frontmatter.definition_files(self._root)
        return [d for f in files if (d := _parse(f, self._root))]

    def get(self, name: str) -> AgentDef | None:
        """Look up a definition by name.

        Args:
            name: The agent's name.

        Returns:
            The definition, or None when no file declares that name.
        """
        return next((d for d in self.scan() if d.name == name), None)

    def using(self, group: str) -> dict[Path, AgentDef]:
        """Return the files that name a permission group, each with its definition.

        Args:
            group: The group's name.
        """
        files = self.by_file()
        return {p: d for p, d in files.items() if group in d.permission_groups}

    def naming_model(self, name: str) -> list[Path]:
        """Return the files whose ``model`` is ``name``.

        Args:
            name: A profile's name or a model's.
        """
        return [p for p, d in self.by_file().items() if d.model == name]

    def by_file(self) -> dict[Path, AgentDef]:
        """Return each file that parses, with its definition."""
        files = frontmatter.definition_files(self._root)
        return {p: d for p in files if (d := _parse(p, self._root))}

    def set_groups(self, path: Path, groups: Sequence[str]) -> None:
        """Change the permission groups one definition file names, and only that.

        A list written over several lines becomes one line, without the comments
        between its items.

        Args:
            path: A file from :meth:`using`.
            groups: The groups it is to name, at least one; exactly one for a file
                with the older ``tool_profile``.

        Raises:
            OSError: The file is a symlink, or it or its groups can't be rewritten;
                it is left as it was.
        """
        change = partial(_with_groups, groups=list(groups))
        _rewrite(path, change, "permission groups")

    def set_model(self, path: Path, model: str) -> None:
        """Change the ``model`` one definition file names, and only that.

        Args:
            path: A file from :meth:`naming_model`.
            model: What it is to name.

        Raises:
            OSError: The file is a symlink, or it or its model can't be rewritten;
                it is left as it was.
        """
        _rewrite(path, partial(with_values, changes={"model": model}), "model")


def _rewrite(path: Path, change: Callable[[str], str | None], what: str) -> None:
    """Replace a definition file with what ``change`` makes of its text."""
    try:
        new = change(read_no_link(path).decode())
    except (OSError, UnicodeDecodeError, frontmatter.FrontmatterError) as error:
        raise OSError(f"{path} could not be changed: {error}") from error
    if new is None:
        raise OSError(f"{path}: chief can't change its {what}")
    mode = path.stat().st_mode & 0o777
    write_private(path, new.encode(), mode, follow_link=False)


def _with_groups(text: str, groups: list[str]) -> str | None:
    """The definition with other groups, or None if anything else would change."""
    if frontmatter.parse(text)[0].get("permission_groups"):
        return with_values(text, {"permission_groups": groups})
    return with_values(text, {"tool_profile": groups[0]})


def _parse(path: Path, root: Path) -> AgentDef | None:
    try:
        return read_definition(path, root)
    except DefinitionError as error:
        # One bad file must not hide the other agents; spawn_agent then reports
        # this one as unknown.
        logger.warning("subagent %s: skipped: %s", path, error)
        return None


_GLOBS = {"type": "array", "items": {"type": "string"}}
_SPAWN_SPEC = ToolSpec(
    name="spawn_agent",
    description=(
        "Run a subagent on a task, detached. action=spawn (default) needs "
        "`task`; `name` picks the agent and defaults to `general`, the "
        "general-purpose one. It returns the subagent's id at once; it "
        "works while you carry on, and its result arrives later as a message "
        "from it. It may message you a question — answer with "
        "send_msg(to=<its id>). With `wait`=true the call blocks and returns "
        "the result instead, or returns early with the subagent's first "
        "question, after which it runs on async. action=list shows your "
        "running subagents; action=cancel needs `id` and stops one of them. "
        "`model` (a model or a model profile) and `effort` override the agent "
        "file's values for this spawn; `effort` beats a profile's. "
        "`permission_groups` name what the subagent may use, added up; `tools` adds "
        "single tools and `deny_tools` "
        "takes them away (both take globs). `tools` needs `permission_groups` named "
        "with it, as it never limits them. With neither groups nor tools named "
        "here or in the agent file, it has the same permissions as this chat. "
        "A run never gets more than this chat has, unless its agent file asks for "
        "more: then the owner is asked on a card for that one run, and it starts "
        "only on a yes. A spawn's own groups and tools only narrow it, and naming "
        "what neither this chat nor the agent has is refused. A change to this chat "
        "while it runs only takes tools away."
    ),
    parameters={
        "type": "object",
        "properties": {
            "action": {"type": "string", "enum": ["spawn", "list", "cancel"]},
            "name": {"type": "string", "description": "agent name; default general"},
            "task": {"type": "string"},
            "wait": {"type": "boolean"},
            "model": {
                "type": "string",
                "description": "spawn: a model profile, or a model as /model takes",
            },
            "effort": {"type": "string", "description": "spawn: reasoning effort"},
            "permission_groups": {
                **_GLOBS,
                "description": 'spawn: the groups to pass on, e.g. ["readonly"]',
            },
            "tools": _GLOBS,
            "deny_tools": _GLOBS,
            "id": {"type": "string", "description": "cancel: the subagent id"},
        },
    },
)


@dataclass(frozen=True)
class _Plan:
    """A spawn that can start: its agent, tool filters and what they read."""

    definition: AgentDef
    admits: list[ToolFilter]
    # The file's permission groups, then the spawn's.
    groups: tuple[list[str], list[str]]


def _nothing_withheld(thread_key: str) -> Set[str]:
    return frozenset()


def _no_run(run_id: str) -> "SubagentRun | None":
    return None


def _elevated(reason: str, chat: str, agent: str, extra: tuple[str, ...]) -> OwnerCard:
    shown = {"chat": chat, "agent": agent, "permissions_beyond_this_chat": list(extra)}
    return OwnerCard(_ELEVATED_RULE, reason=reason, shown=shown, granted=extra)


@dataclass
class SpawnChecks:
    """What a spawn may be given, asked by the tool and by the gate's card.

    Attributes:
        agents: Source of the named subagent definitions.
        groups: The permission groups a chat can pass on, and the checks on a
            spawn's groups and lists.
        check_model: Returns a spawn's ``model``, a profile's name or a model's,
            or raises :class:`UnknownModelError` for neither.
        withheld: Tools a thread's subagents never get, whoever approves.
        runs: Looks up a live run; set once the pool, which is built later, is.
    """

    agents: AgentRegistry
    groups: "PassableGroups"
    check_model: Callable[[str], str]
    withheld: Callable[[str], Set[str]] = _nothing_withheld
    runs: "Callable[[str], SubagentRun | None]" = _no_run

    def plan(
        self,
        context: ToolContext,
        name: str = "",
        model: str = "",
        permission_groups: list[str] | None = None,
        tools: list[str] | None = None,
        deny_tools: list[str] | None = None,
    ) -> _Plan | str:
        """Check a spawn's arguments against its agent file and its chat.

        Args:
            context: The chat the spawn is made in.
            name: The agent; empty for ``DEFAULT_AGENT``.
            model: A model for this run; empty for the agent's.
            permission_groups: The groups the spawn narrows to.
            tools: Single tools it adds to those groups.
            deny_tools: Tools it takes away.

        Returns:
            The plan, or the error the spawn gets.
        """
        name = name or DEFAULT_AGENT
        definition = self.agents.get(name)
        if definition is None:
            known = ", ".join(d.name for d in self.agents.scan()) or "none"
            return f"error: no agent named '{name}' (known: {known})"
        # Copies: the filters read these at each call, and a group's rename on the
        # Settings page changes them.
        own, asked = [*definition.permission_groups], copy(permission_groups or [])
        spawn = (asked, tools or [], deny_tools or [])
        admits = _layers(definition, own, spawn, self.groups, context)
        if isinstance(admits, str):
            return admits
        if model:
            try:
                model = self.check_model(str(model))
            except UnknownModelError as exc:
                return f"error: {exc}"
            definition = replace(definition, model=model)
        return _Plan(definition, admits, (own, asked))

    async def card(self, call: ToolCall, context: ToolContext) -> OwnerCard | None:
        """Name the owner's card for giving work to more than its chat may do.

        That is a spawn asking for more than its chat, and a parent's message to a
        run that got more.

        Args:
            call: Any tool call.
            context: The chat it is made in.

        Returns:
            None for any other call, a spawn or message that will fail anyway, and
            one whose run gets nothing its chat lacks.
        """
        arguments = call.arguments
        if call.name == "send_msg":
            return self._message_card(call, context)
        if call.name != _SPAWN_SPEC.name or arguments.get("action", "spawn") != "spawn":
            return None
        plan = self.plan(
            context, **{k: arguments[k] for k in _CHECKED_ARGUMENTS if k in arguments}
        )
        if isinstance(plan, str) or not _caps(plan.definition):
            return None
        withheld = self.withheld(context.thread_key)
        own, definition = plan.groups[0], plan.definition
        beyond = self.groups.beyond(context, plan.admits, own, definition.tools)
        extra = tuple(tool for tool in beyond if tool not in withheld)
        if not extra:
            return None
        return _elevated(
            _ELEVATED_REASON, context.thread_key, plan.definition.name, extra
        )

    def _message_card(self, call: ToolCall, context: ToolContext) -> OwnerCard | None:
        """The card of a parent's message to its run that got more than the chat."""
        # A run's own message goes up to its parent, and carries the parent's thread.
        if context.subagent is not None:
            return None
        recipients = recipients_of(call.arguments)
        # The router refuses a message to a run that is copied to anyone else, that
        # asks to be told on stop, or whose reply_to is no message id.
        if recipients is None or len(recipients.threads) != 1:
            return None
        reply_to = call.arguments.get("reply_to")
        bad_reply = reply_to and not is_reply_id(str(reply_to))
        if call.arguments.get("tell_on_stop") or bad_reply:
            return None
        run = self.runs(recipients.threads[0])
        if run is None or run.parent_key != context.thread_key or not run.granted:
            return None
        return _elevated(
            _FOLLOW_UP_REASON, context.thread_key, run.agent.name, run.granted
        )


def _caps(definition: AgentDef) -> bool:
    """Whether the file names what its run may use, rather than "same as the chat"."""
    return bool(definition.permission_groups or definition.tools)


def register_spawn_tool(
    registry: ToolRegistry, checks: SpawnChecks, pool: "SubagentPool"
) -> None:
    """Expose spawn_agent (spawn/list/cancel), scoped to the caller's own runs.

    Args:
        registry: Registry the tool is added to.
        checks: Decides what each spawn may be given.
        pool: Runs, lists and cancels the detached subagents.
    """

    async def spawn_agent(
        context: ToolContext | None,
        action: str = "spawn",
        name: str = "",
        task: str = "",
        wait: bool = False,
        model: str = "",
        effort: str = "",
        permission_groups: list[str] | None = None,
        tools: list[str] | None = None,
        deny_tools: list[str] | None = None,
        id: str = "",  # noqa: A002 - tool arg
    ) -> str:
        if context is None:
            return "error: spawn_agent needs a session context"
        parent = context.thread_key
        if action == "list":
            return pool.describe(parent)
        if action == "cancel":
            run = pool.get(id)
            if run is None or run.parent_key != parent:
                return f"error: no running subagent of yours named '{id}'"
            await pool.cancel(id, by="parent")
            return f"cancelled {id}"
        if action != "spawn":
            return f"error: unknown action '{action}' (spawn, list, cancel)"
        plan = checks.plan(context, name, model, permission_groups, tools, deny_tools)
        if isinstance(plan, str):
            return plan
        definition = replace(plan.definition, effort=effort or plan.definition.effort)
        return await pool.spawn(
            parent,
            context.channel,
            definition,
            task,
            wait,
            plan.admits,
            plan.groups,
            context.granted,
        )

    registry.register(Tool(_SPAWN_SPEC, spawn_agent, wants_context=True))


def _layers(
    definition: AgentDef,
    own: list[str],
    spawn: tuple[object, object, object],
    groups: "PassableGroups",
    context: ToolContext,
) -> list[ToolFilter] | str:
    """The agent file's tool filter, then the spawn's, or the error to return."""
    try:
        if definition.invalid:
            raise ToolFilterError(definition.invalid)
        first = groups.layer(context, own, definition.tools, definition.deny_tools)
    except ToolFilterError as exc:
        return f"error: agent '{definition.name}' is invalid: {exc}"
    asked, allow, deny = spawn
    if not (are_names(asked) and are_names(allow) and are_names(deny)):
        return (
            "error: permission_groups, tools and deny_tools must be lists of names "
            "or globs"
        )
    if problem := groups.problem(context, asked, allow, own):
        return f"error: {problem}"
    try:
        second = groups.layer(context, asked, allow, deny)
    except ToolFilterError as exc:
        return f"error: {exc}"
    capped = _caps(definition)
    agents = groups.beyond(context, [first], own, definition.tools) if capped else []
    if refused := groups.outside(context, allow, agents):
        return (
            f"error: tools '{refused}' is beyond what this chat and agent "
            f"'{definition.name}' have"
        )
    return [first, second]
