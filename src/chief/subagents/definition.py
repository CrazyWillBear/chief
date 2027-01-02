"""Agent files: reading them, and changing only what is asked."""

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
        return next(((p, d) for p, d in self.by_file().items() if d.name == name), None)

    def holder(self, name: str, but: Path | None = None) -> str | None:
        """Return the agent or file name that already takes ``name``, in any case.

        Args:
            name: The name wanted.
            but: A file that doesn't count, as it is the one being changed.
        """
        files = frontmatter.definition_files(self._root)
        taken = [d.name for p, d in self.by_file().items() if p != but]
        taken += [f.stem for f in files if f != but]
        # A Mac's disk takes Helper.md and helper.md for one file.
        return next((t for t in taken if t.casefold() == name.casefold()), None)

    def new_path(self, name: str) -> Path:
        """Return the file a new agent of this name goes in.

        Args:
            name: The agent's name.
        """
        return self._root / f"{name}.md"

    def read(self, path: Path) -> str:
        """Return a definition file's text, with Windows line endings as plain ones.

        Args:
            path: The file.

        Raises:
            OSError: It is a symlink, or can't be read.
            UnicodeDecodeError: It is not text.
        """
        return read_no_link(path).decode().replace("\r\n", "\n")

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
    AgentRegistry(path.parent).write(path, new)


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
    text: str,
    changes: Mapping[str, object],
    body: str | None = None,
    *,
    keep_comments: bool = False,
) -> str | None:
    """Change some frontmatter keys, and the body if one is given, and only those.

    A list written over several lines becomes one line, without the comments between
    its items unless they are kept.

    Args:
        text: The definition's text.
        changes: Each key's new value; None takes the key out.
        body: The new instructions; None keeps them.
        keep_comments: Move the comments inside a replaced value above its entry.

    Returns:
        The new text, or None if anything else would change.

    Raises:
        frontmatter.FrontmatterError: ``text`` has no valid frontmatter.
    """
    meta, rest = frontmatter.parse(text)
    _, head, kept = text.split("---", 2)
    for key, value in changes.items():
        head = _with_key(head, key, value, keep_comments)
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


def _with_key(head: str, key: str, value: object, keep_comments: bool) -> str:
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
    start = head.rfind("\n", 0, name.start_mark.index) + 1
    inside = _comments(head, name.end_mark.index, old) if keep_comments else []
    above = "".join(f"{c}\n" for c in inside)
    if value is not None:
        kept = head[start : name.end_mark.index]
        return f"{head[:start]}{above}{kept}{written}{head[end:]}"
    after = head[end:]
    # Nothing else on its last line, so the line goes too.
    if after.split("\n", 1)[0].strip() == "":
        after = after.split("\n", 1)[-1]
    return f"{head[:start]}{above}{after}"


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
