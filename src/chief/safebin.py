"""Absolute paths for the programs the daemon runs outside the shell sandbox.

The daemon runs unsandboxed, and the first ``PATH`` entry of its service
(``~/.local/bin``) is one the sandboxed shell can write. So once the daemon
arms this (:func:`pin`, at boot), it runs a program by name only from a file
neither the shell nor anything else running as this user can change: every
directory read on the way to it, through each symlink, and the file itself
neither owned by this user (who could chmod it back) nor writable by it.
Before that (a CLI run, the owner's or the shell's own), names go to ``PATH``
as given.
"""

import logging
import os
import subprocess
import sys
from collections.abc import Sequence
from pathlib import Path

logger = logging.getLogger(__name__)

#: Name to absolute path; None until the daemon arms the lookup.
_pinned: dict[str, str] | None = None


class NoSafeBinary(FileNotFoundError):
    """No copy of a program sits where the shell cannot change it."""


def which(name: str) -> str | None:
    """Find a program only where the shell cannot have planted or changed it.

    Args:
        name: The bare program name.

    Returns:
        Its absolute path as found on ``PATH`` (not resolved, so a multi-call
        binary keeps its name), or None when no safe copy is on ``PATH``.
    """
    if _pinned is not None and name in _pinned:
        return _pinned[name]
    for candidate in _candidates(name):
        if not candidate.is_absolute() or not os.access(candidate, os.X_OK):
            continue
        if _unchangeable(candidate):
            # As found, not resolved: a multi-call binary reads its argv[0].
            return str(candidate)
        logger.warning("not running %s: it can be changed by this user", candidate)
    return None


def _candidates(name: str) -> list[Path]:
    dirs = os.environ.get("PATH", os.defpath).split(os.pathsep)
    found = [Path(directory) / name for directory in dirs]
    if sys.platform == "darwin":
        # A /usr/bin tool Xcode also ships is xcrun's shim, which trusts a
        # lookup cache in this user's temp dir; run the developer dir's copy
        # instead. git's shim is dropped even with no developer dir.
        developer = _developer_dir()
        real = developer / "usr/bin" / name if developer else None
        preferred = [real] if real and (name == "git" or real.exists()) else []
        if preferred or name == "git":
            found = preferred + [p for p in found if p.parent != Path("/usr/bin")]
    return found


def _developer_dir() -> Path | None:
    try:
        done = subprocess.run(
            ["/usr/bin/xcode-select", "-p"], capture_output=True, text=True, timeout=10
        )
    except (OSError, subprocess.SubprocessError):
        return None
    out = done.stdout.strip()
    return Path(out) if done.returncode == 0 and out else None


def _unchangeable(path: Path) -> bool:
    """Every directory a lookup of ``path`` reads, and the file it reaches, locked."""
    here, todo, links = Path("/"), list(path.parts[1:]), 0
    try:
        while todo:
            if not _locked(here):
                return False
            part = todo.pop(0)
            here = here.parent if part == ".." else here / part
            if here.is_symlink():
                links += 1
                if links > 40:
                    return False
                # A relative target continues from the link's directory.
                target = Path(os.readlink(here))
                here = Path("/") if target.is_absolute() else here.parent
                todo[:0] = target.parts[1:] if target.is_absolute() else target.parts
    except OSError:
        return False
    return _locked(here) and here.is_file()


def _locked(path: Path) -> bool:
    try:
        owner = os.stat(path).st_uid
    except OSError:
        return False
    # The shell runs as this uid, so it can chmod what it owns back to writable;
    # a group-writable dir (Homebrew's, group admin) it can write as is.
    return owner != os.getuid() and not os.access(path, os.W_OK)


def pin(required: Sequence[str]) -> None:
    """Arm the safe lookup for this process, resolving the programs it needs.

    Args:
        required: Programs the daemon can't run without.

    Raises:
        NoSafeBinary: One of them has no safe copy on ``PATH``.
    """
    global _pinned
    _pinned = {}
    for name in required:
        found = which(name)
        if found is None:
            raise NoSafeBinary(
                f"no safe {name}: every {name} on PATH is missing or sits where "
                "this user (so the shell) can change it; install one in a "
                "root-owned directory such as /usr/bin"
            )
        _pinned[name] = found


def exe(name: str) -> str:
    """The program to spawn for ``name``.

    Args:
        name: The bare program name.

    Returns:
        Its safe absolute path once armed; ``name`` itself before.

    Raises:
        NoSafeBinary: Armed, and no safe copy exists.
    """
    if _pinned is None:
        return name
    found = which(name)
    if found is None:
        raise NoSafeBinary(f"no safe {name} on PATH")
    _pinned[name] = found
    return found
