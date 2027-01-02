"""Subagents: named agent definitions, their tool filter, and the spawn tool.

A definition is a markdown file in the agents dir (YAML frontmatter: name,
description, optional permission_groups, tools and deny_tools globs, model and
effort; body: its system prompt). What the file grants caps the run, and a
spawn's own groups and tools only narrow it (``chief.subagents.tool_filter``).
A file with neither groups nor ``tools`` caps nothing: same as the chat.
A spawn with no ``name`` runs ``DEFAULT_AGENT``, the seeded ``general``. A spawn
starts a detached run (``chief.subagents.pool``) that talks to its
parent over ``send_msg``; ``wait=true`` keeps the old blocking form. Subagents
can never spawn further subagents.
"""

import json
import logging
from collections.abc import Callable, Mapping, Sequence, Set
from copy import copy
from dataclasses import dataclass, replace
from pathlib import Path
from typing import TYPE_CHECKING, Any, TypeGuard

import yaml

from chief import frontmatter
from chief.agent.timestamps import STAMP_NOTE
from chief.config import OFF
from chief.private_file import write_private
from chief.provider.base import ToolSpec
from chief.provider.markers import MARKERS_NOTE, TURN_END_NOTE
from chief.provider.model_names import UnknownModelError, validate_model_name
from chief.subagents.tool_filter import (
    SUBAGENT_NEVER,
    FilteredTools,
    SubagentScope,
    ToolFilter,
    ToolFilterError,
)
from chief.tools import Tool, ToolContext, ToolRegistry
from chief.tools.nofollow import leads_out, read_no_link

__all__ = [
    "DEFAULT_AGENT",
    "PREAMBLE",
    "SUBAGENT_NEVER",
    "AgentDef",
    "AgentRegistry",
    "FilteredTools",
    "SubagentScope",
    "register_spawn_tool",
]

if TYPE_CHECKING:  # the pool imports this module's AgentDef
    from chief.subagents.passable import PassableGroups
    from chief.subagents.pool import SubagentPool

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


@dataclass(frozen=True)
class AgentDef:
    """One parsed subagent definition file."""

    name: str
    description: str
    system_prompt: str
    tools: tuple[str, ...]  # allow globs; empty = every tool (minus spawn)
    model: str | None
    effort: str | None = None
    permission_groups: tuple[str, ...] = ()  # the run's groups, added up
    deny_tools: tuple[str, ...] = ()
    #: Why the file can't run (a bad permission group, tool or deny entry);
    #: spawn_agent reports it.
    invalid: str | None = None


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
        files = frontmatter.definition_files(self._root)
        parsed = {path: _parse(path, self._root) for path in files}
        return {p: d for p, d in parsed.items() if d and group in d.permission_groups}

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
        try:
            text = read_no_link(path).decode()
            new = _with_groups(text, list(groups))
        except (OSError, UnicodeDecodeError, frontmatter.FrontmatterError) as error:
            raise OSError(f"{path} could not be changed: {error}") from error
        if new is None:
            raise OSError(f"{path}: chief can't change its permission groups")
        mode = path.stat().st_mode & 0o777
        write_private(path, new.encode(), mode, follow_link=False)


def _with_groups(text: str, groups: list[str]) -> str | None:
    """The definition with other groups, or None if anything else would change."""
    meta, body = frontmatter.parse(text)
    several = bool(meta.get("permission_groups"))
    key = "permission_groups" if several else "tool_profile"
    value = groups if several else groups[0]
    _, head, rest = text.split("---", 2)
    entries = yaml.compose(head, Loader=yaml.SafeLoader).value
    found = next(((name, old) for name, old in entries if name.value == key), None)
    if found is None:
        return None
    name, old = found
    # A list with a line for each item ends where its last item does.
    by_line = isinstance(old, yaml.SequenceNode) and not old.flow_style
    last = old.value[-1] if by_line else old
    end = len(head[: last.end_mark.index].rstrip())
    # JSON is YAML too, and keeps a name like `yes` a string.
    line = f"{head[: name.end_mark.index]}: {json.dumps(value, ensure_ascii=False)}"
    new = f"---{line}{head[end:]}---{rest}"
    try:
        same = frontmatter.parse(new) == ({**meta, key: value}, body)
    except frontmatter.FrontmatterError:
        return None
    return new if same else None


def _parse(path: Path, root: Path) -> AgentDef | None:
    if leads_out(path, root):
        logger.warning("subagent %s: skipped: links out of %s", path, root)
        return None
    # Reading a pipe waits for a writer.
    if not path.is_file():
        logger.warning("subagent %s: skipped: not a file", path)
        return None
    try:
        meta, body = frontmatter.parse(path.read_text())
    except (OSError, UnicodeDecodeError, frontmatter.FrontmatterError) as exc:
        # One bad file must not hide the other agents; spawn_agent then reports
        # this one as unknown.
        logger.warning("subagent %s: skipped: %s", path, exc)
        return None
    lists = {
        "permission_groups": _groups(meta),
        "tools": meta.get("tools") or [],
        "deny_tools": meta.get("deny_tools") or [],
    }
    bad = [key for key, value in lists.items() if not _names(value)]
    problem = f"{bad[0]} must be a list of names or globs" if bad else None
    if not problem and meta.get("tool_profile"):
        if meta.get("permission_groups"):
            problem = (
                "names both tool_profile and permission_groups; keep permission_groups"
            )
        elif lists["tools"]:
            # They used to narrow the profile; read as today's they would widen it.
            problem = (
                "names both tool_profile and tools, and tools now adds to the groups; "
                "write permission_groups instead of tool_profile, plus tools or "
                "deny_tools"
            )
    return AgentDef(
        name=str(meta.get("name") or path.stem),
        description=str(meta.get("description") or "").strip(),
        system_prompt=body.strip(),
        tools=tuple(lists["tools"]) if not bad else (),
        model=meta.get("model"),
        effort=_effort(meta.get("effort")),
        # Kept beside another mistake, so that a renamed group is renamed here too.
        permission_groups=(
            tuple(lists["permission_groups"]) if "permission_groups" not in bad else ()
        ),
        deny_tools=tuple(lists["deny_tools"]) if not bad else (),
        invalid=problem,
    )


def _groups(meta: Mapping[str, object]) -> Any:
    """The file's groups; the older single ``tool_profile`` is a list of one."""
    if meta.get("permission_groups"):
        return meta["permission_groups"]
    profile = meta.get("tool_profile")
    return [str(profile)] if profile else []


def _names(value: object) -> TypeGuard[list[str]]:
    return isinstance(value, list) and all(isinstance(v, str) and v for v in value)


def _effort(raw: object) -> str | None:
    # YAML reads a bare `off` as False, which is the owner's "send none".
    if raw is False:
        return OFF
    return str(raw) if raw else None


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
        "`model` and `effort` override the agent file's values for this spawn. "
        "`permission_groups` name what the subagent may use, added up; `tools` adds "
        "single tools and `deny_tools` "
        "takes them away (both take globs). `tools` needs `permission_groups` named "
        "with it, as it never limits them. With neither groups nor tools named "
        "here or in the agent file, it has the same permissions as this chat. "
        "It never gets more than this chat or "
        "its agent file allows, and a change to this chat while it runs only takes "
        "tools away."
    ),
    parameters={
        "type": "object",
        "properties": {
            "action": {"type": "string", "enum": ["spawn", "list", "cancel"]},
            "name": {"type": "string", "description": "agent name; default general"},
            "task": {"type": "string"},
            "wait": {"type": "boolean"},
            "model": {"type": "string", "description": "spawn: validated like /model"},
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


def register_spawn_tool(
    registry: ToolRegistry,
    agents: AgentRegistry,
    pool: "SubagentPool",
    model_aliases: Set[str],
    default_model: Callable[[], str],
    groups: "PassableGroups",
) -> None:
    """Expose spawn_agent (spawn/list/cancel), scoped to the caller's own runs.

    Args:
        registry: Registry the tool is added to.
        agents: Source of the named subagent definitions.
        pool: Runs, lists and cancels the detached subagents.
        model_aliases: Configured aliases a spawn's ``model`` may name.
        default_model: The live default model, read at each spawn to validate
            a ``model`` against.
        groups: The permission groups a chat can pass on, and the checks on a
            spawn's groups and lists.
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
        name = name or DEFAULT_AGENT
        definition = agents.get(name)
        if definition is None:
            known = ", ".join(d.name for d in agents.scan()) or "none"
            return f"error: no agent named '{name}' (known: {known})"
        # Copies: the filters read these at each call, and a group's rename on the
        # Settings page changes them.
        own, asked = [*definition.permission_groups], copy(permission_groups or [])
        spawn = (asked, tools or [], deny_tools or [])
        admits = _layers(definition, own, spawn, groups, context)
        if isinstance(admits, str):
            return admits
        if model:
            try:
                model = validate_model_name(
                    model, aliases=model_aliases, default_model=default_model()
                )
            except UnknownModelError as exc:
                return f"error: {exc}"
        definition = replace(
            definition,
            model=model or definition.model,
            effort=effort or definition.effort,
        )
        return await pool.spawn(
            parent, context.channel, definition, task, wait, admits, (own, asked)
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
    if not (_names(asked) and _names(allow) and _names(deny)):
        return (
            "error: permission_groups, tools and deny_tools must be lists of names "
            "or globs"
        )
    if problem := groups.problem(context, asked, allow):
        return f"error: {problem}"
    try:
        return [first, groups.layer(context, asked, allow, deny)]
    except ToolFilterError as exc:
        return f"error: {exc}"
