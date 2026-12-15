"""The git operations ``chief update`` performs on the code checkout.

Core code is read-only on a box, so an update is a plain fast-forward to the
release tag: no merge, no local layer, nothing to resolve. A checkout carrying
its own commits cannot fast-forward, and is left exactly as it is.
"""

import subprocess
from pathlib import Path

from chief.gitrun import run_git

#: Local git work is fast; a fetch is not, so it carries its own bound.
GIT_TIMEOUT_SECONDS = 60.0
FETCH_TIMEOUT_SECONDS = 120.0


class GitError(RuntimeError):
    """A git command failed in a way the update cannot continue past."""


def git(repo_dir: Path, *args: str, timeout: float = GIT_TIMEOUT_SECONDS) -> str:
    """Run git in a checkout.

    Args:
        repo_dir: The git checkout.
        *args: Arguments to ``git``.
        timeout: Seconds before the call is abandoned.

    Returns:
        Git's stdout.

    Raises:
        GitError: Git exited non-zero or timed out.
    """
    code, out, err = _run(repo_dir, args, timeout)
    if code != 0:
        raise GitError(f"git {' '.join(args)} failed: {(err or out).strip()}")
    return out


def head(repo_dir: Path) -> str:
    """Resolve HEAD to a commit hash.

    Args:
        repo_dir: The git checkout.

    Returns:
        The commit hash.

    Raises:
        GitError: Git failed.
    """
    return git(repo_dir, "rev-parse", "HEAD").strip()


def dirty_tracked(repo_dir: Path) -> str:
    """List modified tracked files; untracked instance data never counts.

    Args:
        repo_dir: The git checkout.

    Returns:
        Porcelain status lines, empty when the tracked tree is clean.

    Raises:
        GitError: Git failed.
    """
    return git(repo_dir, "status", "--porcelain", "--untracked-files=no").strip()


#: uv's lockfile: regenerated state, owned by the release.
LOCKFILE = "uv.lock"


def discard_lock_drift(repo_dir: Path) -> None:
    """Throw away an uncommitted rewrite of the lockfile.

    A ``uv run`` on a box whose uv differs from upstream's rewrites the lock;
    that is not an edit anyone made, and left in place it blocks every update
    (#157). Only when it is the sole change: beside other edits the lock is left
    alone and the dirty guard refuses as usual.

    Args:
        repo_dir: The git checkout.

    Raises:
        GitError: Git failed.
    """
    dirty = git(repo_dir, "status", "--porcelain", "--untracked-files=no")
    if [line[3:] for line in dirty.splitlines()] == [LOCKFILE]:
        git(repo_dir, "checkout", "HEAD", "--", LOCKFILE)


def fetch(repo_dir: Path) -> str | None:
    """Fetch branches and tags from origin.

    Args:
        repo_dir: The git checkout.

    Returns:
        An error message, or ``None`` on success.
    """
    # ``--force`` because upstream may have moved a tag; no ``--prune-tags``,
    # which would delete the box's record of a release it still runs.
    code, out, err = _run(
        repo_dir,
        ("fetch", "--force", "--tags", "origin"),
        FETCH_TIMEOUT_SECONDS,
    )
    return None if code == 0 else (err or out).strip()


def contains(repo_dir: Path, commit: str) -> bool:
    """Tell whether HEAD already includes a commit.

    Args:
        repo_dir: The git checkout.
        commit: The commit to look for.

    Returns:
        True when ``commit`` is HEAD or one of its ancestors.
    """
    args = ("merge-base", "--is-ancestor", commit, "HEAD")
    return _run(repo_dir, args, GIT_TIMEOUT_SECONDS)[0] == 0


def fast_forward(repo_dir: Path, tag: str) -> str | None:
    """Move the checked-out branch forward to a release tag, never merging.

    Args:
        repo_dir: The git checkout.
        tag: The release tag.

    Returns:
        An error message, or ``None`` on success. On error nothing has moved.
    """
    args = ("merge", "--ff-only", tag)
    code, out, err = _run(repo_dir, args, GIT_TIMEOUT_SECONDS)
    return None if code == 0 else (err or out).strip()


def _run(repo_dir: Path, args: tuple[str, ...], timeout: float) -> tuple[int, str, str]:
    """Run git and return its exit code, stdout and stderr."""
    try:
        result = run_git(repo_dir, *args, timeout=timeout)
    except subprocess.TimeoutExpired:
        return 1, "", f"git {args[0]} timed out after {timeout:.0f}s"
    return result.returncode, result.stdout, result.stderr
