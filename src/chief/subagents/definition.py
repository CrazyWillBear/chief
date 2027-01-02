"""A subagent definition file: reading it, and changing only what is asked."""

import json
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any, TypeGuard

import yaml

from chief import frontmatter
from chief.config import OFF
from chief.tools.nofollow import leads_out


class DefinitionError(ValueError):
    """A file that is no definition; its text says why."""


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


def read_definition(path: Path, root: Path) -> AgentDef:
    """Read one definition file.

    Args:
        path: The file.
        root: The agents dir, which a link may not lead out of.

    Returns:
        The definition.

    Raises:
        DefinitionError: It can't be read or has no valid frontmatter.
    """
    if leads_out(path, root):
        raise DefinitionError(f"links out of {root}")
    # Reading a pipe waits for a writer.
    if not path.is_file():
        raise DefinitionError("not a file")
    try:
        text = path.read_text()
    except (OSError, UnicodeDecodeError) as error:
        raise DefinitionError(str(error)) from error
    return parse_definition(text, path.stem)


def parse_definition(text: str, stem: str) -> AgentDef:
    """Read a definition from its file's text.

    Args:
        text: The whole file.
        stem: The file's name without ``.md``, the agent's name if it declares none.

    Returns:
        The definition; ``invalid`` says why one that parsed can't run.

    Raises:
        DefinitionError: The frontmatter is missing or invalid.
    """
    try:
        meta, body = frontmatter.parse(text)
    except frontmatter.FrontmatterError as error:
        raise DefinitionError(str(error)) from error
    lists = {
        "permission_groups": _groups(meta),
        "tools": meta.get("tools") or [],
        "deny_tools": meta.get("deny_tools") or [],
    }
    bad = [key for key, value in lists.items() if not are_names(value)]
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
        name=str(meta.get("name") or stem),
        description=str(meta.get("description") or "").strip(),
        system_prompt=body.strip(),
        tools=tuple(lists["tools"]) if not bad else (),
        model=str(meta["model"]) if meta.get("model") else None,
        effort=_effort(meta.get("effort")),
        # Kept beside another mistake, so that a renamed group is renamed here too.
        permission_groups=(
            tuple(lists["permission_groups"]) if "permission_groups" not in bad else ()
        ),
        deny_tools=tuple(lists["deny_tools"]) if not bad else (),
        invalid=problem,
    )


def are_names(value: object) -> TypeGuard[list[str]]:
    """Whether a value is a list of names or globs."""
    return isinstance(value, list) and all(isinstance(v, str) and v for v in value)


def with_values(
    text: str, changes: Mapping[str, object], body: str | None = None
) -> str | None:
    """Change some frontmatter keys, and the body if one is given, and only those.

    A list written over several lines becomes one line, without the comments between
    its items.

    Args:
        text: The definition's text.
        changes: Each key's new value; None takes the key out.
        body: The new instructions; None keeps them.

    Returns:
        The new text, or None if anything else would change.

    Raises:
        frontmatter.FrontmatterError: ``text`` has no valid frontmatter.
    """
    meta, rest = frontmatter.parse(text)
    _, head, kept = text.split("---", 2)
    for key, value in changes.items():
        head = _with_key(head, key, value)
    if body is not None:
        kept = f"\n\n{body}\n" if body else "\n"
        rest = kept
    new = f"---{head}---{kept}"
    wanted = {**meta, **changes}
    wanted = {k: v for k, v in wanted.items() if k not in changes or v is not None}
    try:
        same = frontmatter.parse(new) == (wanted, rest)
    except frontmatter.FrontmatterError:
        return None
    return new if same else None


def _with_key(head: str, key: str, value: object) -> str:
    """The frontmatter's text with one key set, or taken out for None."""
    node: Any = yaml.compose(head, Loader=yaml.SafeLoader)
    entries = node.value if isinstance(node, yaml.MappingNode) else []
    found = next(((name, old) for name, old in entries if name.value == key), None)
    # JSON is YAML too, and keeps a name like `yes` a string.
    written = f": {json.dumps(value, ensure_ascii=False)}"
    if found is None:
        return head if value is None else f"{head.rstrip()}\n{key}{written}\n"
    name, old = found
    # A list with a line for each item ends where its last item does.
    by_line = isinstance(old, yaml.SequenceNode) and not old.flow_style
    last = old.value[-1] if by_line else old
    end = len(head[: last.end_mark.index].rstrip())
    if value is not None:
        return f"{head[: name.end_mark.index]}{written}{head[end:]}"
    start = head.rfind("\n", 0, name.start_mark.index) + 1
    return head[:start] + head[head.find("\n", end) + 1 :]


def _groups(meta: Mapping[str, object]) -> Any:
    """The file's groups; the older single ``tool_profile`` is a list of one."""
    if meta.get("permission_groups"):
        return meta["permission_groups"]
    profile = meta.get("tool_profile")
    return [str(profile)] if profile else []


def _effort(raw: object) -> str | None:
    # YAML reads a bare `off` as False, which is the owner's "send none".
    if raw is False:
        return OFF
    return str(raw) if raw else None
