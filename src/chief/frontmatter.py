"""Frontmatter: split a markdown definition into its YAML head and body."""

from collections.abc import Iterable
from pathlib import Path
from typing import Any

import yaml


class FrontmatterError(ValueError):
    """A file's YAML frontmatter is missing, unclosed, invalid, or not a mapping."""


def parse(text: str, loader: type = yaml.SafeLoader) -> tuple[dict[str, Any], str]:
    """Split markdown text into its frontmatter mapping and body.

    Args:
        text: The file's full text, expected to open with ``---``.
        loader: ``yaml.SafeLoader`` or a subclass of it; never an unsafe loader.

    Returns:
        The frontmatter (empty frontmatter gives ``{}``) and the raw body.

    Raises:
        FrontmatterError: If the frontmatter is missing, has no closing ``---``,
            is not valid YAML, or is not a mapping.
    """
    if not text.startswith("---"):
        raise FrontmatterError("missing YAML frontmatter")
    parts = text.split("---", 2)
    if len(parts) < 3:
        raise FrontmatterError("frontmatter has no closing '---'")
    # PyYAML's constructors leak many error types on malformed values, not just
    # YAMLError; each one still means the file is not valid YAML.
    try:
        meta = yaml.load(parts[1], Loader=loader)
    except Exception as exc:
        raise FrontmatterError(f"frontmatter is not valid yaml ({exc})") from exc
    if meta is None:
        meta = {}
    if not isinstance(meta, dict):
        raise FrontmatterError("frontmatter is not a mapping")
    return meta, parts[2]


def holds_fence(values: Iterable[object]) -> bool:
    """Whether a value would end the frontmatter early, as it holds ``---``."""
    return any("---" in str(value) for value in values)


def definition_files(root: Path) -> list[Path]:
    """List the definition files in a directory.

    Args:
        root: Directory holding the ``*.md`` definitions.

    Returns:
        The files, sorted; ``README.md`` is documentation and is left out.
    """
    return [f for f in sorted(root.glob("*.md")) if f.name != "README.md"]


def common_problems(path: Path, meta: dict[str, Any], body: str) -> list[str]:
    """Check the fields every definition shares: name, description, body.

    Args:
        path: The file, used to prefix each message.
        meta: Its parsed frontmatter.
        body: Its body text.

    Returns:
        One message per missing name, missing description, or empty body.
    """
    problems = []
    if not str(meta.get("name") or "").strip():
        problems.append(f"{path}: frontmatter missing 'name'")
    if not str(meta.get("description") or "").strip():
        problems.append(f"{path}: frontmatter missing 'description'")
    if not body.strip():
        problems.append(f"{path}: empty body")
    return problems
