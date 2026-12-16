"""Absolute paths for the programs the daemon runs outside the shell sandbox.

The daemon runs unsandboxed, and the first ``PATH`` entry of its service
(``~/.local/bin``) is one the sandboxed shell can write. So once the daemon
arms this (:func:`pin`, at boot), it runs a program by name only from a file
neither the shell nor anything else running as this user can change: the
resolved file and every directory above it unwritable. Before that (a CLI
run, the owner's or the shell's own), names go to ``PATH`` as given.
"""

import logging
import os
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
        Its resolved absolute path, or None when no safe copy is on ``PATH``.
    """
    if _pinned is not None and name in _pinned:
        return _pinned[name]
    for directory in os.environ.get("PATH", os.defpath).split(os.pathsep):
        candidate = Path(directory) / name
        if not candidate.is_absolute() or not os.access(candidate, os.X_OK):
            continue
        real = candidate.resolve()
        # Writable anywhere up the chain means it can be swapped or renamed.
        if any(os.access(p, os.W_OK) for p in (real, *real.parents)):
            logger.warning("not running %s: it can be changed by this user", real)
            continue
        if real.is_file():
            return str(real)
    return None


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
