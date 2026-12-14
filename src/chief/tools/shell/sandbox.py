"""Keep the agent's shells out of ``secrets/`` and the owner's blocked paths.

The daemon reads its keys itself; the shells it spawns for the agent run inside
an OS sandbox that cannot read those paths, so ``cat secrets/...`` fails no
matter what the gate has been told to allow. Every child of the shell inherits
it. macOS uses ``sandbox-exec`` (names stay listable; contents can't be read,
and nothing under a hidden dir can be written, moved, hardlinked, or cloned out
— the rule is by path, so a key given a new path would escape it). Linux uses
``bwrap``: a read-only empty tmpfs over each hidden dir, in its own pid space
(sudo stops working inside, since bwrap sets no_new_privs). Both strip the
core secret env vars and block chief's own owner socket; macOS also denies
signals to other processes, Linux hides the user's D-Bus and systemd sockets.

This hides files; it is not a jail. A fully approved shell can still change
chief's code or config for the daemon to run later — that containment is
separate work.

With the sandbox off (``shell.sandbox: false``) or no working tool, the shell
still runs unsandboxed — the owner's call — and :class:`SandboxNotice` tells the
owner whenever that status changes.
"""

import asyncio
import logging
import os
import secrets
import shutil
import subprocess
import sys
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from pathlib import Path

from chief.tools.shell.frame import resolve_shell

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
    which: Callable[[str], str | None] = shutil.which,
) -> tuple[str, ...]:
    """The argv prefix that runs a command with every ``hidden`` dir unreadable.

    Args:
        hidden: Existing directories to hide.
        sockets: Unix sockets the shell must not connect to (chief's own
            owner socket); Linux also masks the user's D-Bus and systemd
            sockets so ``systemd-run --user`` can't run a command outside.
        strip_env: Environment variables holding secrets, removed first.
        platform: ``sys.platform`` value to pick the tool for.
        which: Looks a tool up on PATH.

    Returns:
        The prefix, or ``()`` when this platform has no sandbox tool installed.
    """
    env = which("env")
    if env is None:
        return ()
    unset = [arg for name in strip_env for arg in ("-u", name)]
    mark = (env, *unset, f"{SANDBOXED_ENV}=1")
    real = [p.resolve() for p in hidden]
    if platform == "darwin" and (tool := which("sandbox-exec")):
        return (*mark, tool, *_macos_args(real, [p.resolve() for p in sockets]))
    if platform.startswith("linux") and (tool := which("bwrap")):
        return (*mark, tool, *_linux_args(real, sockets), "--")
    return ()


def _macos_args(hidden: Sequence[Path], sockets: Sequence[Path]) -> list[str]:
    """sandbox-exec params + profile: deny the dirs, the sockets, other pids."""
    params = [arg for i, p in enumerate(hidden) for arg in ("-D", f"P{i}={p}")]
    params += [arg for i, p in enumerate(sockets) for arg in ("-D", f"S{i}={p}")]
    paths = " ".join(f'(subpath (param "P{i}"))' for i in range(len(hidden)))
    # By path, so moving, hardlinking, or cloning a key out (giving it a path
    # outside the rule) must be denied too, not just reading it.
    profile = (
        "(version 1)(allow default)"
        f"(deny file-read-data file-write* file-link file-clone {paths})"
        "(deny signal (target others))"
    )
    for i in range(len(sockets)):
        profile += (
            "(deny network-outbound "
            f'(remote unix-socket (path-literal (param "S{i}"))))'
        )
    return [*params, "-p", profile]


def _linux_args(hidden: Sequence[Path], sockets: Sequence[Path]) -> list[str]:
    """Bwrap args: own pid space, read-only empty dirs over hidden, no sockets."""
    # --unshare-pid: the shell can't signal (or see) the daemon. --die-with-
    # parent: a timeout that kills bwrap takes everything inside with it.
    args = ["--dev-bind", "/", "/", "--unshare-pid", "--die-with-parent"]
    args += ["--proc", "/proc"]
    runtime = os.environ.get("XDG_RUNTIME_DIR")
    dirs = list(hidden)
    files = [p for p in sockets if p.exists()]
    if runtime:
        dirs += [d for d in (Path(runtime) / "systemd",) if d.is_dir()]
        files += [f for f in (Path(runtime) / "bus",) if f.exists()]
    for d in dirs:
        # Read-only, so a write fails loudly instead of landing in a scratch
        # layer that vanishes when the shell restarts.
        args += ["--tmpfs", str(d), "--remount-ro", str(d)]
    for f in files:
        args += ["--ro-bind", "/dev/null", str(f)]
    return args


@dataclass(frozen=True)
class Sandbox:
    """The shell argv to spawn, and why it is unsandboxed (None = sandboxed)."""

    argv: tuple[str, ...]
    problem: str | None


def build_sandbox(
    argv: tuple[str, ...],
    secrets_dir: Path,
    blocked: Sequence[Path],
    *,
    enabled: bool,
    prefix: Callable[[tuple[Path, ...]], tuple[str, ...]] = sandbox_prefix,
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
    return Sandbox((*wrapper, *argv), None)


async def probe_sandbox(
    secrets_dir: Path,
    blocked: Sequence[Path],
    sockets: Sequence[Path],
    strip_env: Sequence[str],
    enabled: bool,
) -> Sandbox:
    """Build the sandbox for this host's shell at boot, off the event loop.

    Args:
        secrets_dir: Always hidden.
        blocked: ``shell.blocked_paths``, expanded by :func:`blocked_dirs`.
        sockets: Sockets the shell may not connect to.
        strip_env: Secret-bearing environment variables to drop.
        enabled: ``shell.sandbox``.

    Returns:
        The shell argv to spawn and why it is unsandboxed, if it is.
    """

    def prefix(hidden: tuple[Path, ...]) -> tuple[str, ...]:
        return sandbox_prefix(hidden, sockets, strip_env)

    return await asyncio.to_thread(
        build_sandbox,
        resolve_shell(),
        secrets_dir,
        blocked,
        enabled=enabled,
        prefix=prefix,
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
            text = "Shell sandbox is back on: commands can't read secrets/ again."
        else:
            text = (
                f"⚠ Shell is NOT sandboxed ({problem}). Commands can read "
                "secrets/ and shell.blocked_paths until this is fixed."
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
