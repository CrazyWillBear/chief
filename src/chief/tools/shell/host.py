"""Stateful host shell drivers: the persistent subprocess and its per-thread router.

Host-native — a real subprocess of the daemon, no RPC; the only sandbox is the
secrets/ read block :mod:`chief.tools.shell.sandbox` wraps the argv in.
:class:`_Shell` owns one long-lived shell whose ``export``/``cd``/jobs persist
across commands; each command is parse-checked
(:func:`~chief.tools.shell.frame._shell_syntax_error`) then framed with a unique
sentinel carrying ``$?`` so the readers know where output ends and can recover the
exit code. A per-command timeout SIGINTs then respawns a hung shell (state lost); a
shell that dies mid-command yields a distinct non-zero code, never a bogus 0.
:class:`ShellHost` keeps one shell per thread key. Framing primitives live in
:mod:`chief.tools.shell.frame`; the tool surface in :mod:`chief.tools.shell.service`.
"""

import asyncio
import contextlib
import os
import secrets
import signal
from pathlib import Path

from chief.handover import JOB_ENVS
from chief.tools.shell.frame import (
    ENCODING,
    SHELL_DIED_EXIT_CODE,
    STREAM_LIMIT,
    SYNTAX_ERROR_EXIT_CODE,
    TIMEOUT_EXIT_CODE,
    CommandResult,
    _Acc,
    _DrainEnd,
    _shell_syntax_error,
    resolve_shell,
)

#: Bound on the ``pwd`` asking a live shell where it is.
_CWD_TIMEOUT_SECONDS = 5.0


def _identity(folder: str) -> tuple[int, int] | None:
    """Tell a folder from another made later at its path; None if there is none."""
    try:
        found = os.stat(folder)
    except OSError:
        return None
    return found.st_dev, found.st_ino


class _Shell:
    """One thread's persistent shell subprocess, driven over its stdin pipe."""

    def __init__(self, argv: tuple[str, ...], sentinel: str, workdir: str) -> None:
        self._argv = argv
        self._sentinel = sentinel
        self._workdir = workdir
        #: The start dir a live shell was spawned in.
        self._started_in: tuple[int, int] | None = None
        self._proc: asyncio.subprocess.Process | None = None
        self._lock = asyncio.Lock()

    async def _ensure(self) -> asyncio.subprocess.Process:
        if self._proc is None or self._proc.returncode is not None:
            self._started_in = _identity(self._workdir)
            # Env inheritance is deliberate (host-native, owner-accepted), minus
            # chief's own venv: a command's uv or python must not land in it. Nor is
            # another chief started there one of this one's two jobs.
            own = ("VIRTUAL_ENV", *JOB_ENVS)
            env = {k: v for k, v in os.environ.items() if k not in own}
            self._proc = await asyncio.create_subprocess_exec(
                *self._argv,
                cwd=self._workdir,
                env=env,
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                start_new_session=True,  # own group so a timeout kills the whole tree
                limit=STREAM_LIMIT,
            )
        return self._proc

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

    async def move(self, workdir: str) -> None:
        """Start in ``workdir`` from now on, ending a shell that started elsewhere.

        A folder removed and made again at the same path counts as elsewhere: the
        old shell would be left in the one that is gone.
        """
        async with self._lock:
            if workdir != self._workdir or _identity(workdir) != self._started_in:
                await self._terminate()
                self._workdir = workdir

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
            return
        with contextlib.suppress(ProcessLookupError):
            pgid = os.getpgid(proc.pid)
            os.killpg(pgid, signal.SIGINT)
            await asyncio.sleep(0.1)
            if proc.returncode is None:
                os.killpg(pgid, signal.SIGKILL)
        with contextlib.suppress(Exception):
            await proc.wait()
        self._proc = None  # forces a fresh shell on the next command

    async def close(self) -> None:
        await self._terminate()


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
        network_argv: tuple[str, ...] | None = None,
    ) -> None:
        """Configure the host; no shell is spawned until a command runs.

        Args:
            workdir: Directory each shell starts in; created on first use.
            timeout: Default seconds a command may run.
            output_limit: Per-stream cap on captured output.
            argv: Shell argv to spawn; defaults to :func:`resolve_shell`.
            sentinel: Output-boundary marker; random per process by default.
            network_argv: Shell argv for a run granted network; defaults to
                ``argv``.
        """
        self._workdir = workdir
        self._timeout = timeout
        self._output_limit = output_limit
        self._argv = argv or resolve_shell()
        self._network_argv = network_argv
        #: Random per-process marker so a command's output can't spoof the boundary.
        self._sentinel = sentinel or f"__CHIEF_SENTINEL_{secrets.token_hex(12)}__"
        self._shells: dict[str, _Shell] = {}

    async def cwd(self, thread_key: str, start: str | None = None) -> str:
        """Where a thread's next command would run.

        Args:
            thread_key: The thread whose shell is asked.
            start: The thread's start dir; None for the host's.

        Returns:
            Its shell's current directory, or the start dir if it has none.
        """
        start = start or self._workdir
        if (shell := self._shells.get(thread_key)) is None:
            return start
        await shell.move(start)
        return await shell.cwd()

    async def execute(
        self,
        thread_key: str,
        command: str,
        *,
        timeout: float | None = None,
        network_cwd: str | None = None,
        start: str | None = None,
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

        Returns:
            The captured output and exit code.
        """
        Path(self._workdir).mkdir(parents=True, exist_ok=True)
        if network_cwd is not None:
            shell = _Shell(
                self._network_argv or self._argv, self._sentinel, network_cwd
            )
        else:
            start = start or self._workdir
            shell = self._shells.setdefault(
                thread_key, _Shell(self._argv, self._sentinel, start)
            )
            await shell.move(start)
        try:
            return await shell.run(
                command,
                timeout=self._timeout if timeout is None else timeout,
                output_limit=self._output_limit,
            )
        finally:
            if network_cwd is not None:
                await shell.close()

    async def aclose(self) -> None:
        """Terminate every live shell."""
        for shell in self._shells.values():
            await shell.close()
        self._shells.clear()
