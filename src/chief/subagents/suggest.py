"""``suggest_agent``: chief suggests a new agent file, or a change to one.

Nothing is written before the owner's yes on a card showing the whole agent, and
what it replaces. The card is owner-only: no hook, saved rule or squad leader
answers it, and it has no "always".
"""

import re
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml

from chief import frontmatter
from chief.agent.model_defaults import ModelDefaults
from chief.agent.tool_sets import ToolSets
from chief.gate import OwnerCard
from chief.persistence.instructions_edit import InstructionsError, check_instructions
from chief.provider.base import ToolCall, ToolSpec
from chief.subagents import AgentDef, AgentRegistry
from chief.subagents.definition import are_names, parse_definition, with_values
from chief.subagents.tool_filter import run_problem
from chief.tools import Tool, ToolContext, ToolRegistry

SUGGEST_AGENT = "suggest_agent"
_NEW_NAME = re.compile(r"[a-z0-9][a-z0-9_-]{0,63}")

_SPEC = ToolSpec(
    name=SUGGEST_AGENT,
    description=(
        "Suggest a new subagent, or a change to one (`agents/<name>.md`, which "
        "spawn_agent starts by name). Suggest one when you keep writing the same "
        "instructions for subagents. The owner sees it on a card, with what a "
        "change replaces, and nothing is written before a yes. This is the way to "
        "write an agent file. For a change, give only what changes; the rest stays."
    ),
    parameters={
        "type": "object",
        "properties": {
            "name": {"type": "string"},
            "description": {"type": "string", "description": "one line: what for"},
            "instructions": {
                "type": "string",
                "description": "the agent's whole standing instructions",
            },
            "permission_groups": {
                "type": "array",
                "items": {"type": "string"},
                "description": (
                    "empty means the same permissions as the chat, or only the "
                    "file's `tools` if it names any"
                ),
            },
            "model": {
                "type": "string",
                "description": "a model profile; empty means the default profile",
            },
        },
        "required": ["name"],
    },
)


@dataclass(frozen=True)
class _Draft:
    """A suggestion that can be made: what a yes writes, and over what."""

    path: Path
    before: str  # the file's text now; empty for a new agent
    text: str
    old: AgentDef | None
    new: AgentDef


@dataclass(frozen=True)
class AgentSuggestions:
    """The checks, the card and the tool of ``suggest_agent``.

    Attributes:
        agents: The agent files.
        tool_sets: Holds the permission groups there are (live).
        defaults: The model profiles there are (live).
    """

    agents: AgentRegistry
    tool_sets: ToolSets
    defaults: Callable[[], ModelDefaults]

    def refusal(self, call: ToolCall, *, tell_known: bool) -> str | None:
        """Say why a suggestion can't be made, before any card is raised.

        Args:
            call: Any tool call.
            tell_known: Whether the error for an unknown group names every group.
        """
        if call.name != SUGGEST_AGENT:
            return None
        draft = self._draft(call.arguments, tell_known=tell_known)
        return draft if isinstance(draft, str) else None

    async def card(self, call: ToolCall, context: ToolContext) -> OwnerCard | None:
        """The gate's owner rule for :data:`SUGGEST_AGENT`.

        Args:
            call: Any tool call.
            context: The chat it is made in.

        Returns:
            None for any other call, and for one that can't be made.
        """
        if call.name != SUGGEST_AGENT:
            return None
        draft = self._draft(call.arguments)
        if isinstance(draft, str):
            return None
        return OwnerCard(
            SUGGEST_AGENT,
            "This writes an agent file, which chats start by name.",
            shown=self._shown(draft),
            replaces=draft.before,
        )

    def register(self, registry: ToolRegistry) -> None:
        """Register ``suggest_agent``; the gate runs it only after a yes on its card.

        Args:
            registry: The registry to add the tool to.
        """

        async def suggest_agent(
            context: ToolContext | None = None, **arguments: Any
        ) -> str:
            # Only a card sets it, so no other way through the gate writes.
            if context is None or context.replaces is None:
                return "error: an agent is written only on the owner's yes to its card"
            draft = self._draft(arguments)
            if isinstance(draft, str):
                return f"error: nothing was written: {draft}"
            if draft.before != context.replaces:
                return (
                    f"error: {draft.path.name} changed since the card was shown, so "
                    "nothing was written. Read it again before you suggest another "
                    "change."
                )
            try:
                self.agents.write(draft.path, draft.text)
            except OSError as exc:
                return f"error: nothing was written: {exc}"
            return f"saved agent '{draft.new.name}'; spawn_agent can start it now"

        registry.register(Tool(_SPEC, suggest_agent, wants_context=True))

    def _draft(
        self, arguments: Mapping[str, Any], *, tell_known: bool = True
    ) -> _Draft | str:
        """Build what a suggestion would write, or say why it can't be made."""
        if extra := sorted(set(arguments) - set(_SPEC.parameters["properties"])):
            return f"{SUGGEST_AGENT} takes no argument {', '.join(extra)}"
        given = {k: v for k, v in arguments.items() if v is not None}
        if problem := _wrong_type(given):
            return problem
        name = given.get("name", "").strip()
        if not name:
            return f"{SUGGEST_AGENT} needs a name"
        found = self.agents.find(name)
        if found is None:
            path = self.agents.new_path(name)
            # `readme.md` is documentation, never an agent.
            if not _NEW_NAME.fullmatch(name) or name == "readme":
                return (
                    f"bad name '{name}': use lowercase letters, digits, '-' and "
                    "'_', at most 64"
                )
            if (other := self.agents.holder(name)) not in (None, name):
                return (
                    f"there is already an agent or agent file called '{other}', and "
                    "a name that differs only in case counts as the same"
                )
            if path.is_symlink() or path.exists():
                return f"{path.name} already exists and isn't an agent named '{name}'"
            before, meta, body, old = "", {"name": name}, "", None
        else:
            path, old = found
            try:
                before = self.agents.read(path)
                meta, body = frontmatter.parse(before)
            except (OSError, UnicodeDecodeError, frontmatter.FrontmatterError) as exc:
                return f"{path.name} can't be read: {exc}"
        changed = self._changed(
            path.name, meta, body.strip(), given, tell_known=tell_known
        )
        if isinstance(changed, str):
            return changed
        new_meta, new_body = changed
        if old is not None and (new_meta, new_body) == (meta, body.strip()):
            return f"agent '{name}' already reads like that"
        if old is None:
            head = yaml.safe_dump(
                new_meta, sort_keys=False, allow_unicode=True, width=2**31
            )
            text: str | None = f"---\n{head}---\n{new_body}\n"
        else:
            changes = {
                key: new_meta.get(key)
                for key in {**meta, **new_meta}
                if key not in meta or key not in new_meta or meta[key] != new_meta[key]
            }
            kept = None if new_body == body.strip() else new_body
            text = with_values(before, changes, kept, keep_comments=True)
        if frontmatter.holds_fence(new_meta.values()):
            return "a name or description can't hold `---`"
        if text is None:
            return (
                f"chief can't change {path.name} without rewriting the rest of it; "
                "the owner can edit the file"
            )
        new = parse_definition(text, path.stem)
        if problem := run_problem(new, self.tool_sets.lists, tell_known=tell_known):
            return f"the agent would be invalid: {problem}"
        return _Draft(path, before, text, old, new)

    def _changed(
        self,
        file: str,
        meta: dict[str, Any],
        body: str,
        given: Mapping[str, Any],
        *,
        tell_known: bool,
    ) -> tuple[dict[str, Any], str] | str:
        """The file's frontmatter and body with what was given put in."""
        meta = dict(meta)
        if "description" in given:
            meta["description"] = given["description"].strip()
        if "instructions" in given:
            new_body = given["instructions"].strip()
            try:
                check_instructions(file, new_body, body)
            except InstructionsError as exc:
                return str(exc)
            body = new_body
        if not str(meta.get("description") or "").strip():
            return "an agent needs a description"
        if not body:
            return "an agent needs instructions"
        if "permission_groups" in given:
            meta.pop("tool_profile", None)
            meta.pop("permission_groups", None)
            if given["permission_groups"]:
                meta["permission_groups"] = list(given["permission_groups"])
        if "model" in given:
            model = given["model"].strip()
            profiles = self.defaults().profiles
            if model and model not in profiles:
                known = f" (profiles: {', '.join(profiles)})" if tell_known else ""
                return f"unknown model profile '{model}'{known}"
            meta.pop("model", None)
            if model:
                meta["model"] = model
        return meta, body

    def _shown(self, draft: _Draft) -> dict[str, str]:
        """The card's fields: the whole agent, and the old value of each change."""
        old = {} if draft.old is None else self._fields(draft.old)
        what = "new agent, in" if draft.old is None else "changes"
        shown = {"change": f"{what} {draft.path.name}"}
        for key, value in self._fields(draft.new).items():
            if key in old and old[key] != value:
                shown[f"old_{key}"] = old[key]
            shown[key] = value
        return shown

    def _fields(self, agent: AgentDef) -> dict[str, str]:
        """An agent in words, by the tool's argument names."""
        parts = [
            f"{label}: {', '.join(names)}"
            for label, names in (
                ("groups", agent.permission_groups),
                ("tools", agent.tools),
                ("without", agent.deny_tools),
            )
            if names
        ]
        if not (agent.permission_groups or agent.tools):
            parts.insert(0, "Same as the chat")
        fields = {
            "name": agent.name,
            "description": agent.description,
            "instructions": agent.system_prompt,
            "permission_groups": "; ".join(parts),
            "model": agent.model or f"default profile ({self.defaults().default})",
        }
        if agent.effort:
            fields["effort"] = agent.effort
        return fields


def _wrong_type(given: Mapping[str, Any]) -> str | None:
    for key, value in given.items():
        if key == "permission_groups":
            if not are_names(value):
                return "permission_groups must be a list of names"
        elif not isinstance(value, str):
            return f"{key} must be text"
    return None
