"""Agent files: one definition parsed from each, and the changes core makes to them."""

import json
import logging
import re
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from functools import partial
from pathlib import Path
from typing import Any, TypeGuard

import yaml

from chief import frontmatter
from chief.config import OFF
from chief.private_file import write_private
from chief.tools.nofollow import leads_out, read_no_link

logger = logging.getLogger(__name__)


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

    def find(self, name: str) -> tuple[Path, AgentDef] | None:
        """Look up a definition by name, with the file it is in.

        Args:
            name: The agent's name.
        """
        return next(
            ((p, d) for p, d in self._by_file().items() if d.name == name), None
        )

    def new_path(self, name: str) -> Path:
        """Return the file a new agent of this name goes in.

        Args:
            name: The agent's name.
        """
        return self._root / f"{name}.md"

    def read(self, path: Path) -> str:
        """Return a definition file's text.

        Args:
            path: The file.

        Raises:
            OSError: It is a symlink, or can't be read.
            UnicodeDecodeError: It is not text.
        """
        return read_no_link(path).decode()

    def define(self, path: Path, meta: Mapping[str, object], body: str) -> AgentDef:
        """Return the definition a file with this frontmatter and body would give.

        Args:
            path: The file.
            meta: Its frontmatter.
            body: Its body.
        """
        return _definition(path, meta, body)

    def write(self, path: Path, text: str) -> None:
        """Replace a definition file whole, or make it.

        Args:
            path: A file in the agents dir.
            text: Its new text.

        Raises:
            OSError: It could not be written.
        """
        mode = path.stat().st_mode & 0o777 if path.exists() else 0o644
        write_private(path, text.encode(), mode, follow_link=False)

    def using(self, group: str) -> dict[Path, AgentDef]:
        """Return the files that name a permission group, each with its definition.

        Args:
            group: The group's name.
        """
        files = self._by_file()
        return {p: d for p, d in files.items() if group in d.permission_groups}

    def naming_model(self, name: str) -> list[Path]:
        """Return the files whose ``model`` is ``name``.

        Args:
            name: A profile's name or a model's.
        """
        return [p for p, d in self._by_file().items() if d.model == name]

    def _by_file(self) -> dict[Path, AgentDef]:
        """Each file that parses, with its definition."""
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
        _rewrite(path, partial(_with_value, key="model", value=model), "model")


def _rewrite(path: Path, change: Callable[[str], str | None], what: str) -> None:
    """Replace a definition file with what ``change`` makes of its text."""
    try:
        new = change(read_no_link(path).decode())
    except (OSError, UnicodeDecodeError, frontmatter.FrontmatterError) as error:
        raise OSError(f"{path} could not be changed: {error}") from error
    if new is None:
        raise OSError(f"{path}: chief can't change its {what}")
    AgentRegistry(path.parent).write(path, new)


def _with_groups(text: str, groups: list[str]) -> str | None:
    """The definition with other groups, or None if anything else would change."""
    if frontmatter.parse(text)[0].get("permission_groups"):
        return _with_value(text, "permission_groups", groups)
    return _with_value(text, "tool_profile", groups[0])


def edited(text: str, meta: Mapping[str, object], body: str) -> str | None:
    """Change a definition's text to another frontmatter and body, in place.

    Only the keys that differ are touched, and the frontmatter's comments stay.

    Args:
        text: The file's text.
        meta: The frontmatter it is to have.
        body: The body it is to have, stripped.

    Returns:
        The new text, or None if it can't be made without rewriting the rest.

    Raises:
        frontmatter.FrontmatterError: ``text`` has no readable frontmatter.
    """
    old, old_body = frontmatter.parse(text)
    _, head, rest = text.split("---", 2)
    for key in {**old, **meta}:
        if key not in old:
            end = "" if head.endswith("\n") else "\n"
            head += f"{end}{key}: {_json(meta[key])}\n"
        elif key not in meta or old[key] != meta[key]:
            changed = _with_entry(head, key, meta.get(key), keep_comments=True)
            if changed is None:
                return None
            head = changed
    if body != old_body.strip():
        rest = f"\n{body}\n"
    return _checked(f"---{head}---{rest}", meta, body)


def _with_value(text: str, key: str, value: object) -> str | None:
    """The definition with one key changed, or None if anything else would."""
    meta, body = frontmatter.parse(text)
    _, head, rest = text.split("---", 2)
    changed = _with_entry(head, key, value)
    if changed is None:
        return None
    return _checked(f"---{changed}---{rest}", {**meta, key: value}, body.strip())


def _checked(text: str, meta: Mapping[str, object], body: str) -> str | None:
    """The text, if it reads back as this frontmatter and body."""
    try:
        read, read_body = frontmatter.parse(text)
    except frontmatter.FrontmatterError:
        return None
    return text if (read, read_body.strip()) == (meta, body) else None


def _with_entry(
    head: str, key: str, value: object, *, keep_comments: bool = False
) -> str | None:
    """The frontmatter with one entry's value replaced, or dropped for None.

    ``keep_comments`` moves the comments inside the old value above the entry.
    """
    entries = yaml.compose(head, Loader=yaml.SafeLoader).value
    found = next(((name, old) for name, old in entries if name.value == key), None)
    if found is None:
        return None
    name, old = found
    # A list with a line for each item ends where its last item does.
    by_line = isinstance(old, yaml.SequenceNode) and not old.flow_style
    last = old.value[-1] if by_line else old
    end = len(head[: last.end_mark.index].rstrip())
    start = name.start_mark.index
    above = ""
    if keep_comments:
        start = head.rfind("\n", 0, start) + 1
        above = "".join(f"{c}\n" for c in _comments(head, name.end_mark.index, old))
    if value is None:
        after = head[end:]
        # Nothing else on its last line, so the line goes too.
        if after.split("\n", 1)[0].strip() == "":
            after = after.split("\n", 1)[-1]
        return f"{head[:start]}{above}{after}"
    kept = head[start : name.end_mark.index]
    return f"{head[:start]}{above}{kept}: {_json(value)}{head[end:]}"


def _comments(head: str, start: int, node: yaml.Node) -> list[str]:
    """The comments from ``start`` up to the end of a value."""
    # Between nodes there is only punctuation, so a `#` there opens a comment.
    found = re.findall(r"#[^\r\n]*", head[start : node.start_mark.index])
    if isinstance(node, yaml.ScalarNode):
        if node.style in ("|", ">"):  # its first line can end in one
            first = head[node.start_mark.index :].split("\n", 1)[0]
            found += re.findall(r"#[^\r]*", first)
        return found
    children = node.value
    if isinstance(node, yaml.MappingNode):
        children = [child for pair in node.value for child in pair]
    position = node.start_mark.index
    for child in children:
        found += _comments(head, position, child)
        position = child.end_mark.index
    if node.flow_style:
        found += re.findall(r"#[^\r\n]*", head[position : node.end_mark.index])
    return found


def _json(value: object) -> str:
    # JSON is YAML too, and keeps a name like `yes` a string.
    return json.dumps(value, ensure_ascii=False)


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
    return _definition(path, meta, body)


def _definition(path: Path, meta: Mapping[str, object], body: str) -> AgentDef:
    lists = {
        "permission_groups": _groups(meta),
        "tools": meta.get("tools") or [],
        "deny_tools": meta.get("deny_tools") or [],
    }
    bad = [key for key, value in lists.items() if not is_name_list(value)]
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
        model=str(meta["model"]) if meta.get("model") else None,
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


def is_name_list(value: object) -> TypeGuard[list[str]]:
    """Whether a value is a list of non-empty strings."""
    return isinstance(value, list) and all(isinstance(v, str) and v for v in value)


def _effort(raw: object) -> str | None:
    # YAML reads a bare `off` as False, which is the owner's "send none".
    if raw is False:
        return OFF
    return str(raw) if raw else None
