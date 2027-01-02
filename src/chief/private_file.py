"""Write a file whole and never readable by others, or open one through no link."""

import contextlib
import errno
import os
import stat
import tempfile
from collections.abc import Callable
from io import FileIO
from pathlib import Path


class DamagedFile(OSError):
    """A failed in-place write whose old bytes could not be put back."""


def write_private(
    path: Path,
    data: bytes,
    mode: int,
    scratch_dir: Path | None = None,
    check: Callable[[Path], object] | None = None,
    *,
    in_place: bool = False,
    follow_link: bool = True,
) -> None:
    """Write ``data`` to ``path`` at ``mode`` by an fsynced temp file and rename.

    The file is never readable wider than ``mode``, and an interrupted write
    leaves the old ``path`` whole. ``in_place`` gives up the second promise: an
    existing file is rewritten rather than replaced, so a crash during that one
    small write can leave it short. A write that fails there puts the old bytes back.

    Args:
        path: The file to replace. A symlink is followed: its target is
            replaced and the link kept, unless ``follow_link`` is False, when
            the link itself is replaced.
        data: Its new contents.
        mode: Its permission bits.
        scratch_dir: Where the temp file goes; default beside the file
            ``path`` resolves to. It must be on that file's filesystem.
        check: Runs on the temp file before ``path`` is touched; when it
            raises, ``path`` is left as it was.
        in_place: Keep the existing file's inode.
        follow_link: Whether a symlink at ``path`` is written through.

    Raises:
        DamagedFile: An in-place write failed, and so did putting the old bytes back.
        OSError: The write or the rename failed.
        Exception: Whatever ``check`` raised. Either way the temp file is gone.
    """
    # Renaming onto a link replaces the link, so resolve to write through it.
    path = path.resolve() if follow_link else path.parent.resolve() / path.name
    # mkstemp creates it 0600 — not chmod'd after the write, as these files
    # hold ``owner_handles`` — under a name no other writer holds, so a second
    # write landing meanwhile cannot delete or overwrite it.
    scratch = scratch_dir if scratch_dir is not None else path.parent
    scratch.mkdir(parents=True, exist_ok=True)
    fd, name = tempfile.mkstemp(dir=scratch, prefix=f".{path.name}.")
    tmp = Path(name)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        if check is not None:
            check(tmp)
        # The shell sandbox's read-only bind sits on the file itself: renaming
        # over it detaches the bind and leaves the new file writable.
        if in_place and path.exists():
            _rewrite(path, data, mode)
            tmp.unlink(missing_ok=True)
        else:
            tmp.chmod(mode)
            os.replace(tmp, path)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise


# O_PATH (Linux) needs no read permission on the directories walked through.
_DIR_FLAGS = getattr(os, "O_PATH", os.O_RDONLY) | os.O_DIRECTORY | os.O_NOFOLLOW


def open_resolved(path: Path, flags: int, *, make_parents: bool = False) -> int:
    """``os.open`` for an absolute path holding no symlinks.

    Args:
        path: A resolved, absolute path.
        flags: ``os.open`` flags for the file itself.
        make_parents: Create missing directories on the way, and the last one too
            when ``flags`` ask for a directory.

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
        if make_parents and flags & os.O_DIRECTORY:
            with contextlib.suppress(FileExistsError):
                os.mkdir(path.name, dir_fd=folder)
        return os.open(path.name, flags | os.O_NOFOLLOW, 0o666, dir_fd=folder)
    finally:
        os.close(folder)


def anchored(path: Path) -> Path:
    """Resolve ``path`` above its two nearest folders alone.

    :func:`open_resolved` then refuses a link at either of them or at the file.

    Args:
        path: A file in a folder of the data dir that the shell can write.

    Returns:
        The absolute path to open.
    """
    top = path.parent.parent.parent
    return Path(os.path.realpath(top)) / path.relative_to(top)


def read_regular(fd: int, path: Path) -> bytes:
    """Read the whole of an open regular file, and close it.

    Args:
        fd: The descriptor, opened with ``O_NONBLOCK`` so a pipe didn't wait.
        path: What was opened, for the error.

    Returns:
        Its bytes.

    Raises:
        OSError: It is not a regular file, or could not be read.
    """
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise OSError(errno.EINVAL, "not a regular file", str(path))
        with os.fdopen(fd, "rb", closefd=False) as handle:
            return handle.read()
    finally:
        os.close(fd)


def _rewrite(path: Path, data: bytes, mode: int) -> None:
    """Overwrite an existing file's bytes, keeping its inode."""
    # Narrowed before the write, so the new bytes are never readable wider.
    path.chmod(mode)
    # Unbuffered, so nothing left over from a failed write lands later.
    with path.open("r+b", buffering=0) as handle:
        old = handle.read()
        try:
            _overwrite(handle, data)
        except OSError as failed:
            try:
                _overwrite(handle, old)
            except OSError as again:
                why = f"{failed.strerror}, and the old text could not be put back"
                raise DamagedFile(
                    failed.errno, f"{why}, so the file may be damaged", str(path)
                ) from again
            raise


def _overwrite(handle: FileIO, data: bytes) -> None:
    """Make an unbuffered file hold ``data``, on disk."""
    handle.seek(0)
    handle.truncate()
    left = memoryview(data)
    while left:
        left = left[handle.write(left) :]
    os.fsync(handle.fileno())
