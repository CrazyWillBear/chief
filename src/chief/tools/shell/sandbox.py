"""Keep the shell out of the repo's ``secrets/``.

The daemon reads its keys itself; the shells it spawns for the agent run inside
an OS sandbox that cannot read that directory, so ``cat secrets/...`` fails no
matter what the gate has been told to allow. Every child of the shell inherits
it. macOS uses ``sandbox-exec`` (file names stay listable; contents can't be
read, and nothing under it can be moved, hardlinked out, or written);
Linux uses ``bwrap`` to lay an empty tmpfs over the directory (sudo stops
working inside, since bwrap sets no_new_privs).

With no working sandbox tool the shell still runs, unsandboxed, after a loud
warning — the owner's call: a box missing ``bwrap`` keeps its shell.
"""

import logging
import shutil
import subprocess
import sys
from collections.abc import Callable
from pathlib import Path

logger = logging.getLogger("chief.tools.shell.sandbox")

#: Allow everything except reading, writing, or hardlinking under SECRETS. The
#: rule is by path, so moving or hardlinking a key out (giving it a path outside
#: SECRETS) must be denied too, not just reading it.
_MACOS_PROFILE = (
    "(version 1)(allow default)"
    '(deny file-read-data file-write* file-link (subpath (param "SECRETS")))'
)
_PROBE_TIMEOUT_SECONDS = 5.0


def sandbox_prefix(
    secrets_dir: Path,
    platform: str = sys.platform,
    which: Callable[[str], str | None] = shutil.which,
) -> tuple[str, ...]:
    """The argv prefix that runs a command with ``secrets_dir`` unreadable.

    Args:
        secrets_dir: The directory to hide.
        platform: ``sys.platform`` value to pick the tool for.
        which: Looks a tool up on PATH.

    Returns:
        The prefix, or ``()`` when this platform has no sandbox tool installed.
    """
    real = str(secrets_dir.resolve())
    if platform == "darwin" and (tool := which("sandbox-exec")):
        return (tool, "-D", f"SECRETS={real}", "-p", _MACOS_PROFILE)
    if platform.startswith("linux") and (tool := which("bwrap")):
        return (tool, "--dev-bind", "/", "/", "--tmpfs", real, "--")
    return ()


def sandboxed_argv(
    argv: tuple[str, ...],
    secrets_dir: Path,
    prefix: tuple[str, ...] | None = None,
) -> tuple[str, ...]:
    """Wrap a shell argv in the sandbox, or return it bare after a warning.

    The wrapped argv is probed once (runs ``true``): bwrap can be installed yet
    unusable where unprivileged user namespaces are off.

    Args:
        argv: The shell argv to wrap.
        secrets_dir: The directory to hide; created (0700) if missing so the
            sandbox has something to cover.
        prefix: Override for :func:`sandbox_prefix` (tests).

    Returns:
        The sandboxed argv, or ``argv`` unchanged when no sandbox works.
    """
    secrets_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    prefix = sandbox_prefix(secrets_dir) if prefix is None else prefix
    if prefix:
        # ponytail: blocking probe, once per daemon on the first shell command.
        try:
            probe = subprocess.run(
                [*prefix, "true"],
                capture_output=True,
                timeout=_PROBE_TIMEOUT_SECONDS,
                check=False,
            )
            if probe.returncode == 0:
                return (*prefix, *argv)
            reason = probe.stderr.decode(errors="replace").strip()
        except (OSError, subprocess.TimeoutExpired) as exc:
            reason = str(exc)
    else:
        reason = "no sandbox tool (sandbox-exec on macOS, bwrap on Linux)"
    logger.warning("shell is NOT sandboxed — commands can read secrets/: %s", reason)
    return argv
