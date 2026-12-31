"""Stateful host shell drivers: the persistent subprocess and its per-thread router.

Host-native — a real subprocess of the daemon, no RPC; the only sandbox is the
secrets/ read block :mod:`chief.tools.shell.sandbox` wraps the argv in.
:class:`_Shell` owns one long-lived shell whose ``export``/``cd``/jobs persist
across commands; each command is parse-checked (:func:`_shell_syntax_error`) then
framed with a unique sentinel carrying ``$?`` so the readers know where output ends
and can recover the exit code. A per-command timeout SIGINTs then respawns a hung
shell (state lost); a shell that dies mid-command yields a distinct non-zero code,
never a bogus 0.
:class:`ShellHost` keeps one shell per thread key. The tool surface is in
:mod:`chief.tools.shell.service`.
"""

import asyncio
import contextlib
import logging
import os
import secrets
import shutil
import signal
from collections.abc import Callable, Hashable
from dataclasses import dataclass
from functools import partial
from pathlib import Path
from typing import Any

from chief.handover import JOB_ENVS
from chief.tools.shell.line import Answer, Line

logger = logging.getLogger(__name__)

#: Encoding for everything crossing the shell's pipes.
ENCODING = "utf-8"
#: Killed for exceeding its timeout (matches ``timeout(1)``) — a distinct "hung" signal.
TIMEOUT_EXIT_CODE = 124
#: Shell died mid-command (EOF before the sentinel): distinct non-zero, never a bogus 0.
SHELL_DIED_EXIT_CODE = 137
#: Rejected by the pre-flight parse check (the shell's own syntax-error convention).
SYNTAX_ERROR_EXIT_CODE = 2
#: Per-line buffer for the stream readers; the output cap is far smaller anyway.
STREAM_LIMIT = 1 << 20
#: Bound on the ``-n`` parse-check subprocess so a wedged parser can't hang a command
#: forever the way every other path is guarded by the caller's own ``wait_for``.
_SYNTAX_CHECK_TIMEOUT_SECONDS = 5.0
#: Bound on the ``pwd`` asking a live shell where it is.
_CWD_TIMEOUT_SECONDS = 5.0


def resolve_shell() -> tuple[str, ...]:
    """Pick the shell to spawn: ``$SHELL`` if set, else ``bash``, else ``zsh``.

    Returns:
        The argv; bash and zsh get rc-suppressing flags so the shell is
        deterministic.

    Raises:
        RuntimeError: If no usable shell is found.
    """
    candidate = os.environ.get("SHELL", "").strip()
    path = candidate if candidate and Path(candidate).is_file() else None
    if path is None:
        path = shutil.which("bash") or shutil.which("zsh")
    if path is None:
        raise RuntimeError("no usable shell found — set $SHELL or install bash/zsh")
    name = Path(path).name
    if name == "bash":
        return (path, "--norc", "--noprofile")
    if name == "zsh":
        return (path, "-f")
    return (path,)


@dataclass
class CommandResult:
    """One command's captured output + exit status."""

    stdout: str
    stderr: str
    exit_code: int
    truncated: bool

    def as_dict(self) -> dict[str, Any]:
        """Return the result as a plain dict with the four field names as keys."""
        return {
            "stdout": self.stdout,
            "stderr": self.stderr,
            "exit_code": self.exit_code,
            "truncated": self.truncated,
        }


#: The result of a command whose chat or schedule was deleted before it could run.
DROPPED = CommandResult(
    "",
    "this shell is closed: its chat or schedule was deleted",
    SHELL_DIED_EXIT_CODE,
    False,
)


def _rstrip_newlines(text: str) -> str:
    """Drop trailing newlines (like bash ``$(...)`` capture); the sentinel adds one."""
    return text.rstrip("\n")


class _Acc:
    """Accumulates one stream's output up to a cap, then flags truncation."""

    def __init__(self, limit: int) -> None:
        self._limit = limit
        self.parts: list[str] = []
        self.size = 0
        self.truncated = False

    def text(self) -> str:
        return _rstrip_newlines("".join(self.parts))

    def append(self, chunk: str) -> None:
        if self.size >= self._limit:
            self.truncated = True
            return
        room = self._limit - self.size
        take = chunk[:room]
        self.parts.append(take)
        self.size += len(take)
        if len(take) < len(chunk):
            self.truncated = True


@dataclass
class _DrainEnd:
    """How a drain finished: ``saw_sentinel=False`` means EOF first (shell died)."""

    saw_sentinel: bool
    rc: int


async def _shell_syntax_error(argv: tuple[str, ...], command: str) -> str | None:
    """Parse a command with ``<shell> -n`` (no execution); return the error or None."""
    # An unterminated quote or open here-doc would swallow the sentinel and hang
    # until the timeout; a throwaway parser rejects it instantly.
    # A timeout counts as "no error": this is a fast-fail heuristic, not a
    # security boundary (the gate is). The own process group lets the timeout
    # kill any grandchild the -c spawned.
    proc = await asyncio.create_subprocess_exec(
        *argv,
        "-n",
        "-c",
        command,
        stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.DEVNULL,
        stderr=asyncio.subprocess.PIPE,
        start_new_session=True,
    )
    try:
        _, raw = await asyncio.wait_for(
            proc.communicate(), timeout=_SYNTAX_CHECK_TIMEOUT_SECONDS
        )
    except TimeoutError:
        logger.warning("shell syntax pre-check timed out; letting the command proceed")
        with contextlib.suppress(ProcessLookupError):
            os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
        with contextlib.suppress(Exception):
            await proc.wait()
        return None
    diagnostic = raw.decode(ENCODING, errors="replace").strip()
    # bash -n warns on some incomplete constructs with exit 0, so a non-empty
    # diagnostic counts too.
    if proc.returncode != 0 or diagnostic:
        return diagnostic or "syntax error"
    # A trailing line continuation passes -n but would splice onto the sentinel line.
    if (len(command) - len(command.rstrip("\\"))) % 2 == 1:
        return "syntax error: command ends in a dangling line continuation (\\)"
    return None


def _identity(folder: str) -> tuple[int, int] | None:
    """Tell a folder from another made later at its path; None if there is none."""
    try:
        found = os.stat(folder)
    except OSError:
        return None
    return found.st_dev, found.st_ino


def _pid_reused(proc: asyncio.subprocess.Process) -> bool:
    """Tell whether another process has an ended one's pid, so also its group id.

    The system gives neither away while the group still has a member.
    """
    if proc.returncode is None:
        return False
    try:
        os.getpgid(proc.pid)
    except ProcessLookupError:
        return False
    return True


class _Shell:
    """One thread's persistent shell subprocess, driven over its stdin pipe."""

    def __init__(
        self,
        argv: tuple[str, ...],
        sentinel: str,
        workdir: str,
        open_line: Callable[[], Line] | None = None,
    ) -> None:
        self._argv = argv
        self._open_line = open_line
        self._line: Line | None = None
        self._dropped = False
        #: Set by :meth:`mute`.
        self.muted = False
        #: How many of the host's commands are on this shell or waiting for it.
        self.running = 0
        self._sentinel = sentinel
        self._workdir = workdir
        #: The start dir a live shell was spawned in.
        self._started_in: tuple[int, int] | None = None
        self._proc: asyncio.subprocess.Process | None = None
        self._lock = asyncio.Lock()

    async def _ensure(self) -> asyncio.subprocess.Process:
        if self._proc is None or self._proc.returncode is not None:
            await self._terminate()  # what a shell that ended by itself left behind
            self._started_in = _identity(self._workdir)
            # Env inheritance is deliberate (host-native, owner-accepted), minus
            # chief's own venv: a command's uv or python must not land in it. Nor is
            # another chief started there one of this one's two jobs.
            own = ("VIRTUAL_ENV", *JOB_ENVS)
            env = {k: v for k, v in os.environ.items() if k not in own}
            if self._open_line is not None:
                self._line = self._open_line()
                env |= self._line.env
            self._proc = await asyncio.create_subprocess_exec(
                *self._argv,
                cwd=self._workdir,
                env=env,
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                start_new_session=True,  # own group so a timeout kills the whole tree
                limit=STREAM_LIMIT,
                pass_fds=() if self._line is None else (self._line.fd,),
            )
            if self._line is not None:
                self._line.serve()
        return self._proc

    async def _hang_up(self) -> None:
        """Close the shell's line, if it has one."""
        if self._line is not None:
            await self._line.close()
            # Only now: cut short, it is waited for again when the daemon stops.
            self._line = None

    async def run(
        self, command: str, *, timeout: float, output_limit: int
    ) -> CommandResult:
        """Run ``command`` on the persistent shell; capture its output + exit code."""
        syntax_error = await _shell_syntax_error(self._argv, command)
        if syntax_error is not None:
            # Reject up front without touching the shell — writing it would swallow the
            # sentinel and hang until the timeout, losing the session over a typo.
            return CommandResult("", syntax_error, SYNTAX_ERROR_EXIT_CODE, False)
        return await self._locked(command, timeout, output_limit)

    async def move(self, workdir: str, argv: tuple[str, ...]) -> None:
        """Start as ``argv`` in ``workdir`` from now on, ending any other shell.

        A folder removed and made again at the same path counts as another: the
        old shell would be left in the one that is gone.
        """
        async with self._lock:
            now = (self._argv, self._workdir, self._started_in)
            if now != (argv, workdir, _identity(workdir)):
                await self._terminate()
                self._argv, self._workdir = argv, workdir

    async def cwd(self) -> str:
        """Where the next command would run: the start dir with no live shell."""
        if self._proc is None or self._proc.returncode is not None:
            return self._workdir
        result = await self._locked("pwd", _CWD_TIMEOUT_SECONDS, STREAM_LIMIT)
        if result.exit_code != 0 or not result.stdout:
            return self._workdir
        return result.stdout

    async def _locked(
        self, command: str, timeout: float, output_limit: int
    ) -> CommandResult:
        """Exchange one command with the shell, alone on it."""
        async with self._lock:  # one command at a time per shell
            try:
                return await self._exchange(command, timeout, output_limit)
            except asyncio.CancelledError:
                # A cancelled caller (/cancel on a subagent) must not leave the
                # command running to answer the next one: kill it, respawn.
                await self._terminate()
                raise

    async def _exchange(
        self, command: str, timeout: float, output_limit: int
    ) -> CommandResult:
        """Write one framed command and read its output (lock held)."""
        proc = await self._ensure()
        if self._dropped:  # while this command waited, or its shell started
            await self._terminate()
            return DROPPED
        assert proc.stdin is not None and proc.stdout is not None
        assert proc.stderr is not None
        marker = self._sentinel
        # After the command: sentinel + $? on stdout (own line, leading \n) and a
        # bare sentinel on stderr, so each reader knows to stop.
        script = (
            f"{command}\n"
            f"__chief_rc=$?; "
            f"printf '\\n%s %s\\n' {marker} \"$__chief_rc\"; "
            f"printf '%s\\n' {marker} 1>&2\n"
        )
        proc.stdin.write(script.encode(ENCODING))
        await proc.stdin.drain()

        out = _Acc(output_limit)
        err = _Acc(output_limit)
        out_task = asyncio.create_task(self._drain(proc.stdout, out, parse_rc=True))
        err_task = asyncio.create_task(self._drain(proc.stderr, err, parse_rc=False))
        try:
            out_end, _ = await asyncio.wait_for(
                asyncio.gather(out_task, err_task), timeout=timeout
            )
        except TimeoutError:
            out_task.cancel()
            err_task.cancel()
            await asyncio.gather(out_task, err_task, return_exceptions=True)
            await self._terminate()  # SIGINT then kill; state is lost on respawn
            return CommandResult(out.text(), err.text(), TIMEOUT_EXIT_CODE, True)
        truncated = out.truncated or err.truncated
        if not out_end.saw_sentinel:
            # EOF before the sentinel: the shell died mid-command. Report a distinct
            # code (not a masking 0) and force a fresh shell next time.
            await self._terminate()
            return CommandResult(
                out.text(), err.text(), SHELL_DIED_EXIT_CODE, truncated=truncated
            )
        return CommandResult(out.text(), err.text(), out_end.rc, truncated=truncated)

    async def _drain(
        self, stream: asyncio.StreamReader, acc: _Acc, *, parse_rc: bool
    ) -> _DrainEnd:
        """Read lines into ``acc`` until the sentinel; report how the stream ended."""
        marker = self._sentinel
        while True:
            line = await stream.readline()
            if not line:  # EOF — the shell died mid-command (no sentinel)
                return _DrainEnd(saw_sentinel=False, rc=0)
            stripped = line.decode(ENCODING, errors="replace").rstrip("\n")
            if stripped == marker or stripped.startswith(marker + " "):
                rc = 0
                if parse_rc:
                    parts = stripped.split(" ", 1)
                    if len(parts) == 2:
                        with contextlib.suppress(ValueError):
                            rc = int(parts[1])
                return _DrainEnd(saw_sentinel=True, rc=rc)
            acc.append(line.decode(ENCODING, errors="replace"))

    async def _terminate(self) -> None:
        """SIGINT the hung command, then hard-kill its process group; await the exit."""
        proc = self._proc
        if proc is None:
            await self._hang_up()
            return
        # macOS says "not permitted" of a group that has only just ended.
        with contextlib.suppress(ProcessLookupError, PermissionError):
            # The shell started the group, which its background jobs keep alive when it
            # has ended. They also ignore SIGINT.
            if not _pid_reused(proc):
                os.killpg(proc.pid, signal.SIGINT)
                await asyncio.sleep(0.1)
                os.killpg(proc.pid, signal.SIGKILL)
        with contextlib.suppress(Exception):
            await proc.wait()
        self._proc = None  # forces a fresh shell on the next command
        await self._hang_up()

    async def close(self) -> None:
        await self._terminate()

    def drop(self) -> None:
        """Answer and run nothing from now on; :meth:`close` ends what still runs."""
        self._dropped = True
        self.mute()

    def mute(self) -> None:
        """Answer nothing from now on, while what runs goes on."""
        self.muted = True
        self._open_line = None
        if self._line is not None:
            self._line.cut()


class ShellHost:
    """Routes per-thread commands to long-lived shells on the host."""

    def __init__(
        self,
        *,
        workdir: str,
        timeout: float,
        output_limit: int,
        argv: tuple[str, ...] | None = None,
        sentinel: str | None = None,
        answer: Answer | None = None,
    ) -> None:
        """Configure the host; no shell is spawned until a command runs.

        Args:
            workdir: Directory each shell starts in; created on first use.
            timeout: Default seconds a command may run.
            output_limit: Per-stream cap on captured output.
            argv: Shell argv to spawn where a call names none; defaults to
                :func:`resolve_shell`.
            sentinel: Output-boundary marker; random per process by default.
            answer: Answers what a thread's shell asks over its line; None gives
                no shell a line. A run granted network never has one.
        """
        self._workdir = workdir
        self.set_limits(timeout, output_limit)
        self._argv = argv or resolve_shell()
        self._answer = answer
        #: Random per-process marker so a command's output can't spoof the boundary.
        self._sentinel = sentinel or f"__CHIEF_SENTINEL_{secrets.token_hex(12)}__"
        self._shells: dict[Hashable, _Shell] = {}
        self._closing: set[asyncio.Task[None]] = set()

    def set_limits(self, timeout: float, output_limit: int) -> None:
        """Change the limits of every command from now on.

        Args:
            timeout: Default seconds a command may run.
            output_limit: Per-stream cap on captured output.
        """
        self._timeout = timeout
        self._output_limit = output_limit

    async def cwd(
        self,
        thread_key: Hashable,
        start: str | None = None,
        argv: tuple[str, ...] | None = None,
    ) -> str:
        """Where a thread's next command would run.

        Args:
            thread_key: The thread whose shell is asked.
            start: The thread's start dir; None for the host's.
            argv: As in :meth:`execute`.

        Returns:
            Its shell's current directory, or the start dir if it has none.
        """
        start = start or self._workdir
        if (shell := self._shells.get(thread_key)) is None:
            return start
        await shell.move(start, argv or self._argv)
        return await shell.cwd()

    async def execute(
        self,
        thread_key: Hashable,
        command: str,
        *,
        timeout: float | None = None,
        network_cwd: str | None = None,
        start: str | None = None,
        argv: tuple[str, ...] | None = None,
    ) -> CommandResult:
        """Run a command on a thread's persistent shell, spawning it if needed.

        Args:
            thread_key: The thread whose shell runs the command.
            command: The command line.
            timeout: Seconds before the command is killed; None uses the default.
            network_cwd: Run instead in a one-shot shell with a network, starting
                in this directory; the thread's shell is left alone.
            start: Existing directory the thread's shell starts in; None for the
                host's. A live shell that started elsewhere, or in a folder since
                remade at that path, is replaced.
            argv: Shell argv for this run; None for the host's. A live shell
                spawned with another, so inside other walls, is replaced.

        Returns:
            The captured output and exit code.
        """
        Path(self._workdir).mkdir(parents=True, exist_ok=True)
        argv = argv or self._argv
        start = start or self._workdir
        if network_cwd is not None:
            shell = _Shell(argv, self._sentinel, network_cwd)
        else:
            answer = self._answer
            open_line = None if answer is None else partial(Line, thread_key, answer)
            shell = self._shells.setdefault(
                thread_key, _Shell(argv, self._sentinel, start, open_line)
            )
        shell.running += 1
        try:
            if network_cwd is None:
                await shell.move(start, argv)
            return await shell.run(
                command,
                timeout=self._timeout if timeout is None else timeout,
                output_limit=self._output_limit,
            )
        finally:
            shell.running -= 1
            if network_cwd is not None:
                await shell.close()
            elif shell.muted and not shell.running:
                # It was left only for what ran on it. A dropped one is gone already.
                if self._shells.get(thread_key) is shell:
                    self.drop(lambda key: key == thread_key)

    def drop(self, gone: Callable[[Any], bool]) -> None:
        """Close shells without waiting, with whatever still runs in them.

        They get no answer over their line from the moment this returns.

        Args:
            gone: Tells of a shell's key whether to close it.
        """
        for key in [key for key in self._shells if gone(key)]:
            shell = self._shells.pop(key)
            shell.drop()
            # A task of its own: the program that asked for this may die of it.
            closing = asyncio.create_task(shell.close())
            self._closing.add(closing)
            closing.add_done_callback(self._closing.discard)

    def mute(self, unheard: Callable[[Any], bool]) -> None:
        """Answer nothing more over shells' lines, letting only what runs go on.

        An idle shell is closed at once, and a busy one when its command ends.

        Args:
            unheard: Tells of a shell's key whether to mute it.
        """
        self.drop(lambda key: unheard(key) and not self._shells[key].running)
        for key, shell in self._shells.items():
            if unheard(key):
                shell.mute()

    async def aclose(self) -> None:
        """Terminate every live shell."""
        await asyncio.gather(*self._closing, return_exceptions=True)
        # A copy: before a restart, a turn cut short may still start one.
        for shell in list(self._shells.values()):
            await shell.close()
        self._shells.clear()
