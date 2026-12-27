"""The git operations ``chief update`` performs on the code checkout.

Core code is read-only on a box, so an update is a plain fast-forward to the
release tag: no merge, nothing to resolve. A checkout carrying
its own commits cannot fast-forward, and is left exactly as it is. A release
that fails is backed out again with ``reset --keep``.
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


def git_path(repo_dir: Path, name: str) -> Path:
    """Locate a file of this checkout's git directory, linked worktrees included.

    Args:
        repo_dir: The git checkout.
        name: The file's name within the git directory.

    Returns:
        Its path; the file need not exist.

    Raises:
        GitError: Git failed.
    """
    # Git prints it relative to the checkout or absolute; ``/`` takes either.
    return repo_dir / git(repo_dir, "rev-parse", "--git-path", name).strip()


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


def fetch_tag(repo_dir: Path, source: str, tag: str) -> str | None:
    """Fetch one release tag from the source, and nothing else.

    Args:
        repo_dir: The git checkout.
        source: Repo URL or path.
        tag: The release tag.

    Returns:
        An error message, or ``None`` on success.
    """
    # ``--force`` because the source may have moved a tag.
    ref = f"refs/tags/{tag}"
    args = ("fetch", "--no-tags", "--force", source, f"+{ref}:{ref}")
    code, out, err = _run(repo_dir, args, FETCH_TIMEOUT_SECONDS)
    return None if code == 0 else (err or out).strip()


def tag_commit(repo_dir: Path, tag: str) -> str | None:
    """Resolve a tag in the checkout to its commit.

    Args:
        repo_dir: The git checkout.
        tag: The tag name.

    Returns:
        The commit hash, or ``None`` when there is no such tag.
    """
    args = ("rev-parse", "--verify", "--quiet", f"refs/tags/{tag}^{{commit}}")
    code, out, _ = _run(repo_dir, args, GIT_TIMEOUT_SECONDS)
    return out.strip() if code == 0 else None


def reset_to(repo_dir: Path, commit: str) -> str | None:
    """Move the checked-out branch back to a commit, keeping uncommitted edits.

    Args:
        repo_dir: The git checkout.
        commit: The commit to return to.

    Returns:
        An error message, or ``None`` on success. On error nothing has moved.
    """
    # Resolved first, so an option-shaped value never reaches ``reset``.
    spec = f"{commit}^{{commit}}"
    lookup = ("rev-parse", "--verify", "--quiet", "--end-of-options", spec)
    code, found, _ = _run(repo_dir, lookup, GIT_TIMEOUT_SECONDS)
    if code != 0:
        return f"unknown commit {commit!r}"
    args = ("reset", "--keep", found.strip())
    code, out, err = _run(repo_dir, args, GIT_TIMEOUT_SECONDS)
    return None if code == 0 else (err or out).strip()


def has_file(repo_dir: Path, commit: str, path: str) -> bool:
    """Tell whether a commit's tree holds a file.

    Args:
        repo_dir: The git checkout.
        commit: A full commit hash.
        path: The file, relative to the checkout.

    Returns:
        True when it does.

    Raises:
        GitError: Git failed.
    """
    return bool(git(repo_dir, "ls-tree", "--full-tree", commit, "--", path).strip())


def contains(repo_dir: Path, commit: str) -> bool:
    """Tell whether HEAD already includes a commit.

    Args:
        repo_dir: The git checkout.
        commit: The commit to look for.

    Returns:
        True when ``commit`` is HEAD or one of its ancestors.
    """
    return is_ancestor(repo_dir, commit, "HEAD")


def is_ancestor(repo_dir: Path, ancestor: str, descendant: str) -> bool:
    """Tell whether one commit is in another's history.

    Args:
        repo_dir: The git checkout.
        ancestor: The commit to look for.
        descendant: The commit whose history is searched.

    Returns:
        True when ``ancestor`` is ``descendant`` or one of its ancestors.
    """
    args = ("merge-base", "--is-ancestor", "--end-of-options", ancestor, descendant)
    return _run(repo_dir, args, GIT_TIMEOUT_SECONDS)[0] == 0


def fast_forward(repo_dir: Path, commit: str) -> str | None:
    """Move the checked-out branch forward to a release commit, never merging.

    Args:
        repo_dir: The git checkout.
        commit: The release commit.

    Returns:
        An error message, or ``None`` on success. On error nothing has moved.
    """
    args = ("merge", "--ff-only", commit)
    code, out, err = _run(repo_dir, args, GIT_TIMEOUT_SECONDS)
    return None if code == 0 else (err or out).strip()


def _run(repo_dir: Path, args: tuple[str, ...], timeout: float) -> tuple[int, str, str]:
    """Run git and return its exit code, stdout and stderr."""
    try:
        # Isolated: ~/.gitconfig is the shell's to write (an ext:: or sshCommand).
        result = run_git(repo_dir, *args, timeout=timeout, isolated=True)
    except subprocess.TimeoutExpired:
        return 1, "", f"git {args[0]} timed out after {timeout:.0f}s"
    return result.returncode, result.stdout, result.stderr
