"""The one place chief spawns git: captured text output, a bounded timeout."""

import contextlib
import os
import selectors
import shlex
import signal
import subprocess
import threading
import time
from collections.abc import Iterator, Mapping, Sequence
from pathlib import Path

from chief.safebin import NoSafeBinary, exe

_READ_BYTES = 65536


class GitOutputError(subprocess.SubprocessError):
    """Git, or a program it ran, printed more than the caller allows."""


class GitClosedError(RuntimeError):
    """Git was not run, or was killed, because its :class:`GitRuns` is closed."""


class GitRuns:
    """The git commands an owner has running in threads, to kill when it closes."""

    def __init__(self) -> None:
        """Begin open, with nothing running."""
        self._lock = threading.Lock()
        self._live: set[subprocess.Popen[bytes]] = set()
        self._closed = False

    @contextlib.contextmanager
    def running(
        self, argv: Sequence[str], env: Mapping[str, str] | None
    ) -> Iterator["subprocess.Popen[bytes]"]:
        """Start a command in a session of its own and wait for it on leaving.

        Args:
            argv: The command.
            env: Its environment; None inherits chief's.

        Yields:
            The process, with both its outputs piped.

        Raises:
            GitClosedError: If this is closed, now or before the command is done.
        """
        # Started under the lock, so close() either sees it or keeps it from starting.
        with self._lock:
            if self._closed:
                raise GitClosedError("git is closed")
            proc = subprocess.Popen(
                argv,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                env=env,
                start_new_session=True,
            )
            self._live.add(proc)
        try:
            with proc:
                yield proc
        finally:
            with self._lock:
                self._live.discard(proc)
                closed = self._closed
            if closed:  # whatever a killed git looked like to its reader
                raise GitClosedError("git was closed while it ran")

    def close(self) -> None:
        """Kill every running command with all it started, and let none start."""
        with self._lock:
            self._closed = True
            for proc in self._live:
                # Once it is waited for, its id may be another program's.
                if proc.returncode is None:
                    _kill_group(proc)


def run_git(
    repo_dir: Path | None,
    *args: str,
    timeout: float,
    no_prompt: bool = True,
    isolated: bool = False,
    index: Path | None = None,
    wrap: Sequence[str] = (),
    limit: int | None = None,
    runs: GitRuns | None = None,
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
            this git run code. Only the repository's own config still applies,
            except that git starts the ``ssh`` chief itself would.
            With ``repo_dir``, the repository is pinned to ``repo_dir/.git``:
            no walking up to a parent repo when it is broken, and no
            ``commondir`` file sending git to another repo's config. A linked
            worktree's ``.git`` file still names its common dir. Submodules
            are never looked into and signatures never checked.
        index: The index file to use instead of the repository's own.
        wrap: Argv prefix git runs under, such as a sandbox wrapper. Such a git
            also gets no stdin and a session of its own: a program the repository
            names must not reach the terminal chief runs in.
        limit: Most bytes git may print, on both streams together, before it is
            killed; None for no limit. Set it where a program the repository
            names may be the one printing. Git then runs as it does under ``wrap``.
        runs: Can kill this git from another thread; used only with ``limit``.

    Returns:
        The completed process; a non-zero exit is the caller's to handle.

    Raises:
        subprocess.TimeoutExpired: Git ran past ``timeout``.
        GitOutputError: Git printed over ``limit`` bytes.
        GitClosedError: ``runs`` is closed, or was before git was done.
        chief.safebin.NoSafeBinary: The daemon found no git it can trust.
    """
    where = ["-C", str(repo_dir)] if repo_dir is not None else []
    env = {**os.environ, "GIT_TERMINAL_PROMPT": "0"} if no_prompt else None
    if isolated:
        env = {
            **(env if env is not None else os.environ),
            "GIT_CONFIG_GLOBAL": os.devnull,
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_SSH_COMMAND": _ssh_command(),
            "GIT_SSH_VARIANT": "ssh",  # else git guesses it from the command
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
    argv = [*wrap, exe("git"), *where, *args]
    if limit is not None:
        return _run_limited(argv, env, timeout, limit, runs or GitRuns())
    return subprocess.run(
        argv,
        capture_output=True,
        text=True,
        timeout=timeout,
        env=env,
        stdin=subprocess.DEVNULL if wrap else None,
        start_new_session=bool(wrap),
    )


def _ssh_command() -> str:
    """The ssh git may start: only one the daemon would run itself."""
    try:
        return shlex.quote(exe("ssh"))
    except NoSafeBinary as exc:
        # Most git calls need none, so only one that does fails, and says why.
        return f"echo {shlex.quote(str(exc))} >&2; exit 1; :"


def _run_limited(
    argv: list[str],
    env: Mapping[str, str] | None,
    timeout: float,
    limit: int,
    runs: GitRuns,
) -> "subprocess.CompletedProcess[str]":
    """Run a command, killing it and all it started past ``timeout`` or ``limit``."""
    deadline = time.monotonic() + timeout
    with runs.running(argv, env) as proc:
        try:
            stdout, stderr = _read_limited(proc, deadline, timeout, limit)
            proc.wait(max(0.0, deadline - time.monotonic()))
        except BaseException:
            _kill_group(proc)
            raise
    # Paths in stdout must be exact; stderr is only ever shown.
    said = stderr.decode(errors="replace")
    return subprocess.CompletedProcess(argv, proc.returncode, stdout.decode(), said)


def _kill_group(proc: "subprocess.Popen[bytes]") -> None:
    """Kill a command and all it started, unless it has just ended by itself."""
    # Its own session, so this is git's process group and not chief's. macOS says
    # "not permitted" of a group whose last process has ended.
    with contextlib.suppress(ProcessLookupError, PermissionError):
        os.killpg(proc.pid, signal.SIGKILL)


def _read_limited(
    proc: "subprocess.Popen[bytes]", deadline: float, timeout: float, limit: int
) -> tuple[bytes, bytes]:
    """Read both streams to their end, holding no more than ``limit`` and one read."""
    assert proc.stdout is not None and proc.stderr is not None
    out, err = bytearray(), bytearray()
    with selectors.DefaultSelector() as selector:
        selector.register(proc.stdout, selectors.EVENT_READ, out)
        selector.register(proc.stderr, selectors.EVENT_READ, err)
        while selector.get_map():
            left = deadline - time.monotonic()
            if left <= 0:
                raise subprocess.TimeoutExpired(proc.args, timeout)
            for key, _ in selector.select(left):
                if chunk := os.read(key.fd, _READ_BYTES):
                    key.data.extend(chunk)
                else:
                    selector.unregister(key.fileobj)
            if len(out) + len(err) > limit:
                raise GitOutputError(f"git printed over {limit} bytes")
    return bytes(out), bytes(err)
