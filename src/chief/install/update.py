"""``chief update``: fast-forward this box to the newest release.

Deterministic git and ``uv`` only. It fetches, works out the newest release,
moves the checkout forward to it and syncs the dependencies. It restarts
nothing: the daemon keeps running the old code until ``restart``.

It only ever fast-forwards, so a checkout carrying its own commits, or with
uncommitted changes to tracked files, is refused and left as it is.

Exit codes: ``0`` updated or nothing to do, ``1`` refused or failed.
"""

import subprocess
from collections.abc import Callable
from pathlib import Path

from chief.install import checkout, releases

#: A cold sync downloads wheels, so it gets minutes.
SYNC_TIMEOUT_SECONDS = 600.0


def sync_deps(repo_dir: Path) -> str | None:
    """Install the locked dependencies of the checked-out code.

    Args:
        repo_dir: The box's git checkout.

    Returns:
        An error message, or ``None`` on success.
    """
    try:
        result = subprocess.run(
            ["uv", "sync", "--frozen"],
            cwd=repo_dir,
            timeout=SYNC_TIMEOUT_SECONDS,
            capture_output=True,
            text=True,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        return str(exc)
    return None if result.returncode == 0 else (result.stderr or result.stdout).strip()


def update(
    *,
    repo_dir: Path,
    say: Callable[[str], None] = print,
    sync: Callable[[Path], str | None] = sync_deps,
) -> int:
    """Fast-forward the checkout to the newest release and sync its deps.

    Args:
        repo_dir: The box's git checkout.
        say: Sink for progress and error lines.
        sync: Installs the dependencies; returns an error message or ``None``.

    Returns:
        ``0`` updated or nothing to do, ``1`` refused or failed.
    """
    try:
        return _update(repo_dir=repo_dir, say=say, sync=sync)
    except checkout.GitError as exc:
        say(f"error: {exc}")
        return 1


def _update(
    *,
    repo_dir: Path,
    say: Callable[[str], None],
    sync: Callable[[Path], str | None],
) -> int:
    failure = checkout.fetch(repo_dir)
    if failure is not None:
        say(f"git fetch failed: {failure}")
        return 1
    release = releases.newest_release(repo_dir)
    if release is None:
        say("no releases found upstream — nothing to update to.")
        return 1
    if checkout.contains(repo_dir, release.commit):
        say(f"already up to date ({release.tag}).")
        return 0
    checkout.discard_lock_drift(repo_dir)
    dirty = checkout.dirty_tracked(repo_dir)
    if dirty:
        say(f"uncommitted changes to tracked files — discard them first:\n{dirty}")
        return 1
    failure = checkout.fast_forward(repo_dir, release.tag)
    if failure is not None:
        say(
            f"this checkout carries local commits not in {release.tag}; code is "
            "read-only now — move them out by hand (docs/OPERATIONS.md)\n"
            f"{failure}"
        )
        return 1
    failure = sync(repo_dir)
    if failure is not None:
        say(
            f"moved to {release.tag}, but the dependency sync failed: run "
            f"`uv sync --frozen` before restarting.\n{failure}"
        )
        return 1
    say(f"updated to {release.tag}. Restart to run it (chief: the restart tool).")
    return 0
