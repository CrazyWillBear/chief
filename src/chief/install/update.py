"""``chief update``: switch this box to the source's newest release tag.

Deterministic git and ``uv`` only. It lists the tags the configured source
publishes, fetches the newest, moves the checkout forward to it and syncs the
dependencies. A failed sync puts the checkout back. It restarts nothing; it
leaves the marker :mod:`.update_guard` reads, which reverts a release that does
not boot.

It only ever fast-forwards onto a release, so a checkout carrying its own
commits, or with uncommitted changes to tracked files, is refused and left as
it is.

Exit codes: ``0`` updated or nothing to do, ``1`` refused or failed.
"""

import subprocess
from collections.abc import Callable
from pathlib import Path

from chief.install import checkout, releases
from chief.install.update_guard import (
    PendingUpdate,
    marker_path,
    read_pending,
    reverted_reason,
    update_lock,
    write_pending,
)
from chief.safebin import NoSafeBinary, exe

#: A cold sync downloads wheels, so it gets minutes.
SYNC_TIMEOUT_SECONDS = 600.0
#: How long to wait for a boot that only looks at the marker.
_LOCK_SECONDS = 5.0


def sync_deps(repo_dir: Path) -> str | None:
    """Install the locked dependencies of the checked-out code.

    Args:
        repo_dir: The box's git checkout.

    Returns:
        An error message, or ``None`` on success.
    """
    try:
        result = subprocess.run(
            # uv's user config is the shell's to write (an index to install from).
            [exe("uv"), "sync", "--frozen", "--no-config"],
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
    source: str,
    say: Callable[[str], None] = print,
    sync: Callable[[Path], str | None] = sync_deps,
    on_switched: Callable[[str], None] | None = None,
    retry_reverted: bool = False,
    only_look: Callable[[str], None] | None = None,
) -> int:
    """Switch the checkout to the source's newest release and sync its deps.

    Args:
        repo_dir: The box's git checkout.
        source: Repo whose ``vX.Y.Z`` tags are the releases.
        say: Sink for progress and error lines.
        sync: Installs the dependencies; returns an error message or ``None``.
        on_switched: Called with the tag once the checkout has moved to it.
        retry_reverted: Whether to try a release again that this box reverted.
        only_look: Called with the tag of a newer release instead of moving to it.

    Returns:
        ``0`` updated or nothing to do, ``1`` refused or failed.
    """
    try:
        release = _fetch_newest(repo_dir, source, say)
        if release is None:
            return 1
        with update_lock(marker_path(repo_dir), _LOCK_SECONDS) as free:
            if not free:
                say(
                    "refused: another update, or the way back from one, is running. "
                    "Try again once it is over."
                )
                return 1
            if checkout.contains(repo_dir, release.commit):
                say(f"already up to date ({release.tag}).")
                return 0
            reason = reverted_reason(repo_dir, release.commit)
            if reason is not None and not retry_reverted:
                say(
                    f"refused: {release.tag} was tried here and reverted ({reason}). "
                    "The owner can try it again with `chief update` in a terminal."
                )
                return 1
            if only_look is not None:
                only_look(release.tag)
                return 0
            if not _switch(repo_dir, release, say, sync):
                return 1
    except checkout.GitError as exc:
        say(f"error: {exc}")
        return 1
    say(f"updated to {release.tag}.")
    if on_switched is not None:
        on_switched(release.tag)
    return 0


def _fetch_newest(
    repo_dir: Path, source: str, say: Callable[[str], None]
) -> releases.Release | None:
    """Fetch the source's newest release; say why and return ``None`` if unable."""
    found = releases.remote_releases(source)
    if found is None:
        say(f"could not list releases at {source} (offline? auth?)")
        return None
    if not found:
        say(f"no releases found at {source} — nothing to update to.")
        return None
    release = found[-1]
    failure = checkout.fetch_tag(repo_dir, source, release.tag)
    if failure is not None:
        say(f"git fetch failed: {failure}")
        return None
    if checkout.tag_commit(repo_dir, release.tag) != release.commit:
        say(f"refused: the {release.tag} tag moved while it was being fetched.")
        return None
    return release


def _switch(
    repo_dir: Path,
    release: releases.Release,
    say: Callable[[str], None],
    sync: Callable[[Path], str | None],
) -> bool:
    """Move onto the release, leaving the revert marker; False if nothing moved."""
    try:
        exe("uv")  # the daemon's armed lookup; a CLI run gets the name back
    except NoSafeBinary as exc:
        say(
            f"refused: {exc}: every uv on PATH can be changed by this user, so by "
            "the shell. Install uv in a root-owned directory (such as "
            "/usr/local/bin), or run `chief update` in a terminal."
        )
        return False
    checkout.discard_lock_drift(repo_dir)
    dirty = checkout.dirty_tracked(repo_dir)
    if dirty:
        say(f"uncommitted changes to tracked files — discard them first:\n{dirty}")
        return False
    previous = checkout.head(repo_dir)
    label = releases.tag_at(repo_dir, previous) or previous[:12]
    marker = marker_path(repo_dir)
    earlier = read_pending(marker)
    if earlier is not None and earlier.boots:
        # Otherwise the checkout was moved by hand since, and the marker is stale.
        if earlier.target_commit == previous:
            say(
                f"refused: {earlier.target} is still being tried out, which takes a "
                "few minutes from its first start. Update again once chief is up."
            )
            return False
    elif earlier is not None and checkout.is_ancestor(
        repo_dir, earlier.previous, previous
    ):
        # A switch that never booted is not somewhere to revert to.
        previous, label = earlier.previous, earlier.previous_label
    # Before anything moves: whatever boots from now on is this release on trial.
    write_pending(marker, PendingUpdate(previous, label, release.tag, release.commit))
    failure = checkout.fast_forward(repo_dir, release.commit)
    if failure is not None:
        if earlier is None:
            marker.unlink(missing_ok=True)
        else:
            write_pending(marker, earlier)
        say(
            f"this checkout carries local commits not in {release.tag}; code is "
            "read-only now — move them out by hand (docs/OPERATIONS.md)\n"
            f"{failure}"
        )
        return False
    failure = sync(repo_dir)
    if failure is not None:
        if _back_out(repo_dir, release.tag, previous, label, failure, say, sync):
            marker.unlink(missing_ok=True)
        return False
    return True


def _back_out(
    repo_dir: Path,
    tag: str,
    previous: str,
    label: str,
    failure: str,
    say: Callable[[str], None],
    sync: Callable[[Path], str | None],
) -> bool:
    """Return to the previous commit after a failed sync, and say how it went.

    False when the release stays checked out: its marker then lets a boot revert it.
    """
    stuck = checkout.reset_to(repo_dir, previous)
    if stuck is not None:
        say(
            f"dependency sync for {tag} failed and the revert did too — fix the "
            f"checkout by hand before restarting.\n{failure}\n{stuck}"
        )
        return False
    resync = sync(repo_dir)
    say(f"dependency sync for {tag} failed; reverted to {label}.\n{failure}")
    if resync is not None:
        say(f"run `uv sync --frozen` before restarting.\n{resync}")
    return True
