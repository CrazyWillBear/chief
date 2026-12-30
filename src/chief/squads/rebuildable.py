"""Ignored files that tools make again, so removing a worktree loses nothing of them."""

from fnmatch import fnmatchcase

#: Ignored files and folders that tools make again, wherever they are in a checkout.
REBUILDABLE = (
    ".venv",
    "node_modules",
    "__pycache__",
    "*.pyc",
    ".cache",
    ".pytest_cache",
    ".mypy_cache",
    ".ruff_cache",
    ".tox",
    ".DS_Store",
)


def rebuildable(path: str) -> bool:
    """Whether a path is, or is inside, something tools make again."""
    return any(
        fnmatchcase(part, name) for part in path.split("/") for name in REBUILDABLE
    )
