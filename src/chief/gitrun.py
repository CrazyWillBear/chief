"""The one place chief spawns git: captured text output, a bounded timeout."""

import os
import subprocess
from collections.abc import Sequence
from pathlib import Path

from chief.safebin import exe


def run_git(
    repo_dir: Path | None,
    *args: str,
    timeout: float,
    no_prompt: bool = True,
    isolated: bool = False,
    index: Path | None = None,
    wrap: Sequence[str] = (),
) -> "subprocess.CompletedProcess[str]":
    """Run git and capture its output as text.

    Args:
        repo_dir: Checkout to run in via ``git -C``; ``None`` omits ``-C``.
        *args: Arguments to ``git``.
        timeout: Seconds before the call is abandoned.
        no_prompt: Set ``GIT_TERMINAL_PROMPT=0`` so an auth-required remote
            call fails fast instead of hanging on a credential prompt. When
            false, git inherits the environment unchanged.
        isolated: Ignore the user's and system git config and run no hooks or
            fsmonitor, so nothing writable by the user's own programs can make
            this git run code. Only the repository's own config still applies.
            With ``repo_dir``, the repository is pinned to ``repo_dir/.git``:
            no walking up to a parent repo when it is broken, and no
            ``commondir`` file sending git to another repo's config. A linked
            worktree's ``.git`` file still names its common dir. Submodules
            are never looked into and signatures never checked.
        index: The index file to use instead of the repository's own.
        wrap: Argv prefix git runs under, such as a sandbox wrapper. Such a git
            also gets no stdin and a session of its own: a program the repository
            names must not reach the terminal chief runs in.

    Returns:
        The completed process; a non-zero exit is the caller's to handle.

    Raises:
        subprocess.TimeoutExpired: Git ran past ``timeout``.
        chief.safebin.NoSafeBinary: The daemon found no git it can trust.
    """
    where = ["-C", str(repo_dir)] if repo_dir is not None else []
    env = {**os.environ, "GIT_TERMINAL_PROMPT": "0"} if no_prompt else None
    if isolated:
        env = {
            **(env if env is not None else os.environ),
            "GIT_CONFIG_GLOBAL": os.devnull,
            "GIT_CONFIG_NOSYSTEM": "1",
        }
        settings = (
            f"core.hooksPath={os.devnull}",
            "core.fsmonitor=false",
            # A nested repo's own config would run when git checks its status.
            "diff.ignoreSubmodules=all",
            "status.submoduleSummary=false",
            "submodule.recurse=false",
            "log.showSignature=false",
            # No detached gc or maintenance left writing after git returns.
            "gc.auto=0",
            "maintenance.auto=false",
        )
        where += [arg for setting in settings for arg in ("-c", setting)]
        if repo_dir is not None:
            git_dir = repo_dir.absolute() / ".git"
            env["GIT_DIR"] = str(git_dir)
            env["GIT_WORK_TREE"] = str(repo_dir.absolute())
            if not git_dir.is_file():
                env["GIT_COMMON_DIR"] = str(git_dir)
    if index is not None:
        env = {**(env if env is not None else os.environ), "GIT_INDEX_FILE": str(index)}
    return subprocess.run(
        [*wrap, exe("git"), *where, *args],
        capture_output=True,
        text=True,
        timeout=timeout,
        env=env,
        stdin=subprocess.DEVNULL if wrap else None,
        start_new_session=bool(wrap),
    )
