"""Keep the agent's shells out of ``secrets/`` and the owner's blocked paths.

The daemon reads its keys itself; the shells it spawns for the agent run inside
an OS sandbox that cannot read those paths, so ``cat secrets/...`` fails no
matter what the gate has been told to allow. Every child of the shell inherits
it. macOS uses ``sandbox-exec`` (names stay listable; contents can't be read,
and nothing under a hidden path can be written, moved, or hardlinked out — the
rule is by path, so a key given a new path would escape it). Linux uses
``bwrap``: an empty tmpfs over each hidden dir, ``/dev/null`` over each hidden
file (sudo stops working inside, since bwrap sets no_new_privs).

With the sandbox off (``shell.sandbox: false``) or no working tool, the shell
still runs unsandboxed — the owner's call — and :class:`SandboxNotice` tells the
owner whenever that status changes.
"""

import asyncio
import logging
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


def sandbox_prefix(
    hidden: Sequence[Path],
    platform: str = sys.platform,
    which: Callable[[str], str | None] = shutil.which,
) -> tuple[str, ...]:
    """The argv prefix that runs a command with every ``hidden`` path unreadable.

    Args:
        hidden: Existing paths to hide (dirs or files).
        platform: ``sys.platform`` value to pick the tool for.
        which: Looks a tool up on PATH.

    Returns:
        The prefix, or ``()`` when this platform has no sandbox tool installed.
    """
    real = [p.resolve() for p in hidden]
    mark = (env, f"{SANDBOXED_ENV}=1") if (env := which("env")) else ()
    if platform == "darwin" and (tool := which("sandbox-exec")):
        params = [arg for i, p in enumerate(real) for arg in ("-D", f"P{i}={p}")]
        paths = " ".join(f'(subpath (param "P{i}"))' for i in range(len(real)))
        profile = (
            "(version 1)(allow default)"
            f"(deny file-read-data file-write* file-link {paths})"
        )
        return (*mark, tool, *params, "-p", profile)
    if platform.startswith("linux") and (tool := which("bwrap")):
        masks = [
            arg
            for p in real
            for arg in (
                ("--tmpfs", str(p))
                if p.is_dir()
                else ("--ro-bind", "/dev/null", str(p))
            )
        ]
        return (*mark, tool, "--dev-bind", "/", "/", *masks, "--")
    return ()


@dataclass(frozen=True)
class Sandbox:
    """The shell argv to spawn, and why it is unsandboxed (None = sandboxed)."""

    argv: tuple[str, ...]
    problem: str | None


def build_sandbox(
    argv: tuple[str, ...],
    secrets_dir: Path,
    blocked_paths: Sequence[str],
    *,
    enabled: bool,
    prefix: Callable[[tuple[Path, ...]], tuple[str, ...]] = sandbox_prefix,
) -> Sandbox:
    """Wrap a shell argv in the sandbox, probing once that it actually starts.

    ``bwrap`` can be installed yet unusable (unprivileged user namespaces off),
    so the wrapped argv must run ``true`` before it is trusted.

    Args:
        argv: The bare shell argv.
        secrets_dir: Always hidden; created (0700) if missing so there is
            something to cover.
        blocked_paths: More paths to hide (``~`` expands); missing ones are
            skipped with a log line, since neither tool can mask a path that
            doesn't exist.
        enabled: ``shell.sandbox``; False runs bare, reported as a problem.
        prefix: Builds the wrapper for the hidden paths (tests override it).

    Returns:
        The sandboxed argv, or the bare argv plus the reason.
    """
    if not enabled:
        return Sandbox(argv, "turned off (shell.sandbox: false)")
    secrets_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    hidden = [secrets_dir]
    for raw in blocked_paths:
        path = Path(raw).expanduser()
        if path.exists():
            hidden.append(path)
        else:
            logger.info("shell.blocked_paths: %s does not exist; skipped", raw)
    wrapper = prefix(tuple(hidden))
    if not wrapper:
        return Sandbox(argv, "no sandbox tool (sandbox-exec on macOS, bwrap on Linux)")
    try:
        probe = subprocess.run(
            [*wrapper, "true"],
            capture_output=True,
            timeout=_PROBE_TIMEOUT_SECONDS,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        return Sandbox(argv, f"sandbox failed to start: {exc}")
    if probe.returncode != 0:
        reason = probe.stderr.decode(errors="replace").strip() or "no output"
        return Sandbox(argv, f"sandbox failed to start: {reason}")
    return Sandbox((*wrapper, *argv), None)


async def probe_sandbox(
    secrets_dir: Path, blocked_paths: Sequence[str], enabled: bool
) -> Sandbox:
    """Build the sandbox for this host's shell at boot, off the event loop.

    Args:
        secrets_dir: Always hidden.
        blocked_paths: ``shell.blocked_paths``.
        enabled: ``shell.sandbox``.

    Returns:
        The shell argv to spawn and why it is unsandboxed, if it is.
    """
    return await asyncio.to_thread(
        build_sandbox, resolve_shell(), secrets_dir, blocked_paths, enabled=enabled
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
