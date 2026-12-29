"""Open an already-resolved path, following no symlink on the way.

A path check and the open after it are two moments, and the agent's shell runs
between them. Resolve once, check that path, then open it here: a symlink
swapped into any part of it since fails the open instead of redirecting it.
"""

import errno
import os
import stat
from pathlib import Path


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


# O_PATH (Linux) needs no read permission on the directories walked through.
_DIR_FLAGS = getattr(os, "O_PATH", os.O_RDONLY) | os.O_DIRECTORY | os.O_NOFOLLOW


def open_resolved(path: Path, flags: int, *, make_parents: bool = False) -> int:
    """``os.open`` for an absolute path holding no symlinks.

    Args:
        path: A resolved, absolute path.
        flags: ``os.open`` flags for the file itself.
        make_parents: Create missing directories on the way.

    Returns:
        The file descriptor.

    Raises:
        OSError: A part of the path is a symlink, or the open failed.
    """
    folder = os.open(path.anchor, _DIR_FLAGS)
    try:
        for part in path.parts[1:-1]:
            try:
                inner = os.open(part, _DIR_FLAGS, dir_fd=folder)
            except FileNotFoundError:
                if not make_parents:
                    raise
                os.mkdir(part, dir_fd=folder)
                inner = os.open(part, _DIR_FLAGS, dir_fd=folder)
            os.close(folder)
            folder = inner
        return os.open(path.name, flags | os.O_NOFOLLOW, 0o666, dir_fd=folder)
    finally:
        os.close(folder)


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
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise OSError(errno.EINVAL, "not a regular file", str(path))
        with os.fdopen(fd, "rb", closefd=False) as handle:
            return handle.read()
    finally:
        os.close(fd)


def is_link_refusal(error: OSError) -> bool:
    """Whether ``error`` is :func:`read_no_link` refusing a symlink."""
    return error.errno == errno.ELOOP
