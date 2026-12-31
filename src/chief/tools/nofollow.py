"""Open an already-resolved path, following no symlink on the way.

A path check and the open after it are two moments, and the agent's shell runs
between them. Resolve once, check that path, then open it here: a symlink
swapped into any part of it since fails the open instead of redirecting it.
"""

import errno
import os
from pathlib import Path

# ``open_resolved`` lives below the packages that can't import this one.
from chief.private_file import open_resolved as open_resolved
from chief.private_file import read_regular


def real_path(path: Path) -> Path:
    """``Path.resolve`` that does not raise on a symlink loop, as 3.12's does.

    The shell can plant a loop. What can't be followed stays in the result, so
    :func:`open_resolved` then refuses it.

    Args:
        path: A path; it need not exist.

    Returns:
        The absolute path with its symlinks followed.
    """
    return Path(os.path.realpath(path))


def leads_out(path: Path, folder: Path) -> bool:
    """Whether a path, its links followed, is outside a folder.

    Args:
        path: A file or folder; it need not exist.
        folder: Where it has to stay; it may be a link itself.
    """
    return not real_path(path).is_relative_to(real_path(folder))


def read_no_link(path: Path) -> bytes:
    """Read a regular file's bytes, refusing a symlink as its last component.

    Used for files the agent's shell can plant a link at, so a link to a secret
    never puts the secret into the prompt. A pipe is refused without waiting on it.

    Args:
        path: The file to read.

    Returns:
        Its bytes.

    Raises:
        OSError: The file is a symlink (``errno.ELOOP``), is not a regular file, or
            could not be read.
    """
    # Without O_NONBLOCK, opening a pipe waits for a writer.
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    return read_regular(fd, path)


def is_link_refusal(error: OSError) -> bool:
    """Whether ``error`` is :func:`read_no_link` refusing a symlink."""
    return error.errno == errno.ELOOP
