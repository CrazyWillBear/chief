"""Keeping the chief-packages clone present and current.

Everything here is bounded and fails soft: ``chief-pkg`` runs through the single
dispatcher, so a git command that hangs here hangs the entire daemon, which is what
an unbounded clone did once. A stale clone is always the better failure.

The daemon's ``update`` tool runs this outside the sandbox, so git gets nothing from
the clone it could run or be sent elsewhere by, and the repo's address comes from
``config.yaml`` alone. The clone only ever moves forward.
"""

import re
import shutil
import subprocess
from dataclasses import dataclass
from pathlib import Path

from chief.gitrun import run_git
from chief.safebin import NoSafeBinary

#: Hard ceiling on the one-time clone.
CLONE_TIMEOUT_SECONDS = 30.0
#: For a fetch that somebody asked for, and for every local git command.
FETCH_TIMEOUT_SECONDS = 30.0
#: Tighter: this one runs on EVERY ``chief-pkg`` run outside the sandbox, so it is
#: latency on every ``list``.
PULL_TIMEOUT_SECONDS = 10.0

#: What a plain ``git clone`` writes into its config. Any other key may name a program
#: (a filter, ``core.sshCommand``) or another address (``url.*.insteadOf``, or a remote
#: named like the address, hence no ``:`` or ``/`` in a remote's name).
_PLAIN_KEY = re.compile(
    r"core\.(repositoryformatversion|filemode|bare|logallrefupdates|symlinks"
    r"|ignorecase|precomposeunicode)"
    r"|extensions\.(objectformat|refstorage)"
    r"|remote\.[\w-]+\.(url|fetch)"
    r"|branch\..+\.(remote|merge)"
)


class CloneError(Exception):
    """The packages clone was left as it is, for the reason given."""


@dataclass(frozen=True)
class Synced:
    """What a sync did.

    Attributes:
        summary: One line for people.
        changed: The files it changed, relative to the clone.
    """

    summary: str
    changed: frozenset[str] = frozenset()


def sync_clone(
    repo_url: str, dest: Path, fetch_timeout: float = FETCH_TIMEOUT_SECONDS
) -> Synced:
    """Clone the packages repo, or move its clone forward to the newest commit.

    Args:
        repo_url: The packages repo, checked by the config.
        dest: Where the clone lives; may be an empty folder.
        fetch_timeout: Seconds a fetch may take.

    Returns:
        What moved.

    Raises:
        CloneError: Nothing moved: git failed, or the clone is not a plain, unchanged
            copy of the repo.
    """
    git_dir = dest / ".git"
    if not git_dir.exists():
        return _clone(repo_url, dest)
    if git_dir.is_symlink() or not git_dir.is_dir():
        raise CloneError("its .git is not a folder of its own")
    # Before any other command, which could already run what the config names.
    listed = _git(dest, "config", "--local", "--list", "--name-only", "-z")
    for key in listed.split("\0"):
        if key and not _PLAIN_KEY.fullmatch(key):
            raise CloneError(f"its .git/config has a setting of its own: {key}")
    if dirty := _git(dest, "status", "--porcelain", "--untracked-files=no"):
        raise CloneError(f"it has changed files:\n{dirty.rstrip()[:500]}")
    _git(dest, "fetch", "--no-tags", "--", repo_url, "HEAD", timeout=fetch_timeout)
    old = _git(dest, "rev-parse", "HEAD").strip()
    new = _git(dest, "rev-parse", "--verify", "FETCH_HEAD^{commit}").strip()
    if _is_ancestor(dest, new, old):
        return Synced(f"already up to date ({old[:12]})")
    if not _is_ancestor(dest, old, new):
        raise CloneError("it has its own history, which packages_repo does not contain")
    _git(dest, "merge", "--ff-only", new)
    names = _git(dest, "diff", "--name-only", "--no-renames", "-z", old, new)
    changed = frozenset(name for name in names.split("\0") if name)
    return Synced(f"moved from {old[:12]} to {new[:12]}", changed)


def _clone(repo_url: str, dest: Path) -> Synced:
    if dest.exists() and any(dest.iterdir()):
        raise CloneError("the folder is not a git clone, and not empty")
    made = not dest.exists()
    dest.mkdir(parents=True, exist_ok=True)
    args = ("clone", "--depth", "1", "--", repo_url, str(dest))
    try:
        _git(None, *args, timeout=CLONE_TIMEOUT_SECONDS)
    except CloneError:
        # A killed git leaves half a clone. Emptied, not removed: running shells have
        # this very folder mounted.
        for left in dest.iterdir():
            shutil.rmtree(left) if left.is_dir() else left.unlink()
        if made:
            dest.rmdir()
        raise
    return Synced("cloned")


def _is_ancestor(dest: Path, ancestor: str, descendant: str) -> bool:
    asked = _run(dest, "merge-base", "--is-ancestor", ancestor, descendant)
    return asked.returncode == 0


def _git(dest: Path | None, *args: str, timeout: float = FETCH_TIMEOUT_SECONDS) -> str:
    result = _run(dest, *args, timeout=timeout)
    if result.returncode != 0:
        said = (result.stderr or result.stdout).strip()
        raise CloneError(f"git {args[0]} failed: {said}")
    return result.stdout


def _run(
    dest: Path | None, *args: str, timeout: float = FETCH_TIMEOUT_SECONDS
) -> "subprocess.CompletedProcess[str]":
    try:
        # Isolated: ~/.gitconfig is the shell's to write (an ext:: or sshCommand).
        return run_git(dest, *args, timeout=timeout, isolated=True)
    except subprocess.TimeoutExpired as exc:
        raise CloneError(f"git {args[0]} timed out after {timeout:g}s") from exc
    except NoSafeBinary as exc:
        raise CloneError(str(exc)) from exc
