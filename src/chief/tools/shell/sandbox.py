"""Wall the agent's shells off from secrets, the network and chief's own files.

The daemon reads its keys itself; the shells it spawns for the agent run inside
an OS sandbox (``sandbox-exec`` on macOS, ``bwrap`` on Linux) that every child
inherits, whatever the gate has been told to allow. The walls:

- ``secrets/`` and the blocked paths can't be read, written or moved out
  (macOS keeps names listable; Linux shows an empty read-only dir);
- no network, DNS included (a call the gate grants one runs in a second argv
  that drops only this wall);
- the code, installed packages and safety files are read-only, and the
  directories above them can't be renamed;
- the core secret env vars are stripped and chief's owner socket is blocked;
  macOS denies signals to other processes, Linux gives the shell its own pid
  space and hides the user's D-Bus and systemd sockets (sudo stops working,
  since bwrap sets no_new_privs).

With the sandbox off (``shell.sandbox: false``) or no working tool, the shell
still runs unsandboxed — the owner's call — and :class:`SandboxNotice` tells the
owner whenever that status changes.
"""

import asyncio
import logging
import secrets
import subprocess
import sys
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from functools import partial
from pathlib import Path

from chief import safebin
from chief.tools.nofollow import real_path
from chief.tools.shell.frame import resolve_shell
from chief.tools.shell.walls import linux_args, macos_args

logger = logging.getLogger("chief.tools.shell.sandbox")

#: File (next to the database) holding the last sandbox status the owner was told.
SANDBOX_STATUS = "shell-sandbox-status"
#: Set to ``1`` in every sandboxed shell, so tools can tell a hidden file from a
#: missing one (bwrap hides even the names under ``secrets/``).
SANDBOXED_ENV = "CHIEF_SANDBOXED"
_PROBE_TIMEOUT_SECONDS = 5.0
#: How long the status notice may take to send; a hung channel can't stall boot.
_NOTICE_TIMEOUT_SECONDS = 10.0


def blocked_dirs(raw_paths: Sequence[str]) -> tuple[Path, ...]:
    """Expand ``shell.blocked_paths`` into the directories to hide.

    Folders only: bwrap can mask a single file only by pinning ``/dev/null``
    over it, and that pin stays on the *old* file when a program saves by
    writing a new copy and renaming it into place, so the shell would read the
    new one. A missing path is skipped too: neither tool can mask it.

    Args:
        raw_paths: The configured paths (``~`` expands).

    Returns:
        The existing directories among them.
    """
    dirs = []
    for raw in raw_paths:
        path = Path(raw).expanduser()
        if path.is_dir():
            dirs.append(path)
        elif path.exists():
            logger.warning("shell.blocked_paths: %s is not a folder; skipped", raw)
        else:
            logger.info("shell.blocked_paths: %s does not exist; skipped", raw)
    return tuple(dirs)


def sandbox_prefix(
    hidden: Sequence[Path],
    sockets: Sequence[Path] = (),
    strip_env: Sequence[str] = (),
    platform: str = sys.platform,
    which: Callable[[str], str | None] = safebin.which,
    *,
    read_only: Sequence[Path] = (),
    network: bool = False,
    writable: Sequence[Path] = (),
) -> tuple[str, ...]:
    """The argv prefix that runs a command inside the sandbox's walls.

    Args:
        hidden: Existing directories to hide.
        sockets: Unix sockets the shell must not connect to (chief's own
            owner socket); Linux also masks the user's D-Bus and systemd
            sockets so ``systemd-run --user`` can't run a command outside.
        strip_env: Environment variables holding secrets, removed first.
        platform: ``sys.platform`` value to pick the tool for.
        which: Looks a tool up on PATH; the default skips any copy the shell
            could have planted, since the wrapper itself runs unsandboxed.
        read_only: Existing paths the shell may read but not change.
        network: Drop the network walls, keeping every other one.
        writable: Existing paths inside ``read_only`` to leave writable.

    Returns:
        The prefix, or ``()`` when this platform has no sandbox tool installed.
    """
    env = which("env")
    if env is None:
        return ()
    unset = [arg for name in strip_env for arg in ("-u", name)]
    # UV_NO_SYNC: uv rewrites a project's .venv before running in it, which
    # fails on the read-only code dir.
    mark = (env, *unset, f"{SANDBOXED_ENV}=1", "UV_NO_SYNC=1")
    real = [real_path(p) for p in hidden]
    walls = [real_path(p) for p in read_only]
    reopened = [real_path(p) for p in writable]
    if platform == "darwin" and (tool := which("sandbox-exec")):
        owned = [real_path(p) for p in sockets]
        args = macos_args(real, owned, walls, network=network, writable=reopened)
        return (*mark, tool, *args)
    if platform.startswith("linux") and (tool := which("bwrap")):
        args = linux_args(real, sockets, walls, network=network, writable=reopened)
        return (*mark, tool, *args, "--")
    return ()


@dataclass(frozen=True)
class Sandbox:
    """The shell argv to spawn, and why it is unsandboxed (None = sandboxed).

    ``network_argv`` is the same sandbox with a network, for a call the gate
    granted one; None when unsandboxed.
    """

    argv: tuple[str, ...]
    problem: str | None
    network_argv: tuple[str, ...] | None = None


def build_sandbox(
    argv: tuple[str, ...],
    secrets_dir: Path,
    blocked: Sequence[Path],
    *,
    enabled: bool,
    prefix: Callable[[tuple[Path, ...]], tuple[str, ...]] = sandbox_prefix,
    network_prefix: Callable[[tuple[Path, ...]], tuple[str, ...]] | None = None,
) -> Sandbox:
    """Wrap a shell argv in the sandbox, after proving it hides ``secrets/``.

    The probe plants a canary in ``secrets_dir`` and reads it through the
    wrapper: the wrapper must start (bwrap can be installed yet unusable) *and*
    the read must fail, so a rule that silently stops matching is caught.

    Args:
        argv: The bare shell argv.
        secrets_dir: Always hidden; created (0700) if missing.
        blocked: More directories to hide (see :func:`blocked_dirs`).
        enabled: ``shell.sandbox``; False runs bare, reported as a problem.
        prefix: Builds the wrapper for the hidden dirs (tests override it).
        network_prefix: Builds the wrapper with a network; None for none.

    Returns:
        The sandboxed argv, or the bare argv plus the reason.
    """
    if not enabled:
        return Sandbox(argv, "turned off (shell.sandbox: false)")
    secrets_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    wrapper = prefix((secrets_dir, *blocked))
    if not wrapper:
        return Sandbox(argv, "no sandbox tool (sandbox-exec on macOS, bwrap on Linux)")
    canary = secrets_dir / ".sandbox-canary"
    token = secrets.token_hex(8)
    try:
        canary.write_text(token)
        probe = subprocess.run(
            [*wrapper, "/bin/sh", "-c", 'cat "$0" 2>/dev/null; exit 0', str(canary)],
            capture_output=True,
            timeout=_PROBE_TIMEOUT_SECONDS,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        return Sandbox(argv, f"sandbox failed to start: {exc}")
    finally:
        canary.unlink(missing_ok=True)
    if probe.returncode != 0:
        reason = probe.stderr.decode(errors="replace").strip() or "no output"
        return Sandbox(argv, f"sandbox failed to start: {reason}")
    if token in probe.stdout.decode(errors="replace"):
        return Sandbox(argv, "sandbox starts but does not hide secrets/")
    online = network_prefix((secrets_dir, *blocked)) if network_prefix else ()
    return Sandbox((*wrapper, *argv), None, (*online, *argv) if online else None)


async def probe_sandbox(
    secrets_dir: Path,
    blocked: Sequence[Path],
    sockets: Sequence[Path],
    strip_env: Sequence[str],
    enabled: bool,
    read_only: Sequence[Path] = (),
) -> Sandbox:
    """Build the sandbox for this host's shell at boot, off the event loop.

    Args:
        secrets_dir: Always hidden.
        blocked: ``shell.blocked_paths``, expanded by :func:`blocked_dirs`.
        sockets: Sockets the shell may not connect to.
        strip_env: Secret-bearing environment variables to drop.
        enabled: ``shell.sandbox``.
        read_only: Paths the shell may not change.

    Returns:
        The shell argv to spawn and why it is unsandboxed, if it is.
    """

    def prefix(hidden: tuple[Path, ...], network: bool = False) -> tuple[str, ...]:
        return sandbox_prefix(
            hidden, sockets, strip_env, read_only=read_only, network=network
        )

    return await asyncio.to_thread(
        build_sandbox,
        resolve_shell(),
        secrets_dir,
        blocked,
        enabled=enabled,
        prefix=prefix,
        network_prefix=partial(prefix, network=True),
    )


class SandboxNotice:
    """Message the owner when the sandbox status changes between boots.

    The last status is kept in a small file (``ok`` or the problem). A first
    boot with a healthy sandbox is quiet; a notice that fails to send leaves the
    file alone, so the next boot tries again.
    """

    def __init__(self, path: Path, send: Callable[[str], Awaitable[None]]) -> None:
        """Remember where the status lives and how to reach the owner.

        Args:
            path: File holding the last status the owner was told.
            send: Delivers one message to the owner.
        """
        self._path = path
        self._send = send

    async def check(self, problem: str | None) -> None:
        """Compare ``problem`` to the last status; on a change, tell the owner.

        Args:
            problem: Why the shell is unsandboxed, or None when it is sandboxed.
        """
        if problem is not None:
            logger.warning("shell is NOT sandboxed: %s", problem)
        status = problem or "ok"
        try:
            last = self._path.read_text().strip()
        except OSError:
            last = "ok"
        if status == last:
            return
        if problem is None:
            text = (
                "Shell sandbox is back on: commands can't read secrets/, reach "
                "the network, or change chief's code and safety files again."
            )
        else:
            text = (
                f"⚠ Shell is NOT sandboxed ({problem}). Commands can read "
                "secrets/ and shell.blocked_paths, reach the network, and change "
                "chief's code and safety files until this is fixed."
            )
        try:
            await asyncio.wait_for(self._send(text), _NOTICE_TIMEOUT_SECONDS)
        except Exception:
            logger.exception("could not tell the owner the shell sandbox status")
            return
        try:
            self._path.write_text(status)
        except OSError:
            logger.warning("could not save %s; may repeat the notice", self._path)
