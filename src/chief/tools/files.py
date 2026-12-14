"""The agent's file tools: read/grep (read-only) and write/edit (gated).

``read_file`` and ``grep`` are ``read_only`` so the gate auto-approves them;
both reach the **full filesystem** the OS user can see, not just the repo.
``write_file`` and ``edit_file`` mutate any path the user can write — no repo
confinement (``.git``/``data``/off-repo all included). Edits are inert until
``restart`` runs the done-check and reboots; the approval gate is the only
guard on where writes land (guardrails: #197).

The one hard carve-out is on *reading*: nothing under the repo's ``secrets/``
comes back through read_file, grep, or edit_file. The check is by file
identity (device + inode), not path text, so symlinks, ``..``, a different
letter case on macOS, firmlinks, and hardlinks all land on the refusal.
write_file may still store a new secret there. The gated ``shell`` tool is
not covered.
"""

import os
import re
from pathlib import Path

from chief.provider.base import ToolSpec
from chief.tools import Tool, ToolRegistry

GREP_MATCH_CAP = 200

_READ_SPEC = ToolSpec(
    name="read_file",
    description=(
        "Read any file the OS user can — your own source, a package manifest, "
        "anything on the machine except the repo's secrets/. Path is absolute "
        "or relative to the repo root."
    ),
    parameters={
        "type": "object",
        "properties": {"path": {"type": "string"}},
        "required": ["path"],
    },
    read_only=True,
)

_GREP_SPEC = ToolSpec(
    name="grep",
    description=(
        "Search files for a regex `pattern` (recursive). Optional `path` sets "
        "the search root (absolute or repo-relative); defaults to the repo. "
        "Returns file:line matches."
    ),
    parameters={
        "type": "object",
        "properties": {"pattern": {"type": "string"}, "path": {"type": "string"}},
        "required": ["pattern"],
    },
    read_only=True,
)

_WRITE_SPEC = ToolSpec(
    name="write_file",
    description=(
        "Write `content` to `path`, replacing it whole and creating parent "
        "dirs. Writes anywhere you have permission. The change is inert until "
        "you `restart` (which runs the done-check and reboots into it)."
    ),
    parameters={
        "type": "object",
        "properties": {"path": {"type": "string"}, "content": {"type": "string"}},
        "required": ["path", "content"],
    },
)

_EDIT_SPEC = ToolSpec(
    name="edit_file",
    description=(
        "Replace every occurrence of `old` with `new` in `path` — a targeted "
        "edit that leaves the rest of the file untouched. Errors if `old` is "
        "absent. Inert until you `restart`."
    ),
    parameters={
        "type": "object",
        "properties": {
            "path": {"type": "string"},
            "old": {"type": "string"},
            "new": {"type": "string"},
        },
        "required": ["path", "old", "new"],
    },
)

_SKIP_DIRS = {".git", "__pycache__", ".venv", "node_modules", ".mypy_cache"}


def _is_secret(path: Path, secrets: Path) -> bool:
    """True when ``path`` is, or is inside, the ``secrets`` directory.

    Compared by identity, not by path text: a string check misses a differently
    cased spelling on a case-insensitive disk (macOS) and firmlinks. A hardlink
    to a secret elsewhere is caught by comparing against every inode in it.
    """
    try:
        secret_dir = secrets.stat()
    except OSError:
        return False  # no secrets/ yet, nothing to protect
    target = path.resolve()
    for candidate in (target, *target.parents):
        try:
            if os.path.samestat(candidate.stat(), secret_dir):
                return True
        except OSError:
            continue  # this part doesn't exist (yet); keep walking up
    # ponytail: rescans secrets/ per file checked (grep pays it per file); fine
    # for a handful of keys, cache the inode set if secrets/ ever gets large.
    try:
        here = target.stat()
    except OSError:
        return False
    return any(
        os.path.samestat(here, inner.stat())
        for inner in secrets.rglob("*")
        if inner.is_file()
    )


def _grep_tree(root: Path, matcher: re.Pattern[str], secrets: Path) -> list[str]:
    """Walk ``root`` (a file or dir) for lines matching ``matcher``, capped."""
    files = [root] if root.is_file() else sorted(root.rglob("*"))
    hits: list[str] = []
    for path in files:
        if not path.is_file() or any(part in _SKIP_DIRS for part in path.parts):
            continue
        if _is_secret(path, secrets):
            continue
        try:
            text = path.read_text()
        except (OSError, UnicodeDecodeError):
            continue  # unreadable or binary — skip, don't fail the whole search
        for number, line in enumerate(text.splitlines(), start=1):
            if matcher.search(line):
                hits.append(f"{path}:{number}:{line}")
                if len(hits) >= GREP_MATCH_CAP:
                    return hits
    return hits


def register_file_tools(registry: ToolRegistry, root: Path) -> None:
    """Register read_file/grep (read-only) and write_file/edit_file.

    Relative paths resolve against ``root``; absolute paths reach anywhere.

    Args:
        registry: The registry to add the tools to.
        root: Directory relative paths resolve against.
    """
    secrets = root / "secrets"

    def resolve(path: str) -> Path:
        p = Path(path)
        return p if p.is_absolute() else root / p

    def refused(path: str) -> str:
        return f"error: {path} is in secrets/, which you may not read"

    async def read_file(path: str) -> str:
        target = resolve(path)
        if _is_secret(target, secrets):
            return refused(path)
        if not target.is_file():
            return f"error: no such file: {path}"
        try:
            return target.read_text()
        except (OSError, UnicodeDecodeError) as exc:
            return f"error: cannot read {path}: {exc}"

    async def grep(pattern: str, path: str | None = None) -> str:
        search = resolve(path) if path is not None else root
        if path is not None and _is_secret(search, secrets):
            return refused(path)
        if not search.exists():
            return f"error: no such path: {path}"
        try:
            matcher = re.compile(pattern)
        except re.error as exc:
            return f"error: bad pattern: {exc}"
        hits = _grep_tree(search, matcher, secrets)
        return "\n".join(hits) if hits else "no matches"

    async def write_file(path: str, content: str) -> str:
        target = resolve(path)
        try:
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(content)
        except OSError as exc:
            return f"error: cannot write {path}: {exc}"
        return f"wrote {path} ({len(content)} bytes)"

    async def edit_file(path: str, old: str, new: str) -> str:
        target = resolve(path)
        if _is_secret(target, secrets):
            return refused(path)
        if not target.is_file():
            return f"error: no such file: {path}"
        try:
            text = target.read_text()
        except (OSError, UnicodeDecodeError) as exc:
            return f"error: cannot read {path}: {exc}"
        count = text.count(old)
        if count == 0:
            return f"error: `old` not found in {path}"
        try:
            target.write_text(text.replace(old, new))
        except OSError as exc:
            return f"error: cannot write {path}: {exc}"
        return f"edited {path} ({count} replacement(s))"

    registry.register(Tool(_READ_SPEC, read_file))
    registry.register(Tool(_GREP_SPEC, grep))
    registry.register(Tool(_WRITE_SPEC, write_file))
    registry.register(Tool(_EDIT_SPEC, edit_file))
