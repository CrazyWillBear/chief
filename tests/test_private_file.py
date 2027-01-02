"""An in-place write that fails puts the old bytes back, or says it couldn't."""

import errno
import os
from pathlib import Path

import pytest

from chief.private_file import DamagedFile, write_private

OLD, NEW = b"the old text\n", b"new\n"


def fail_syncs(monkeypatch: pytest.MonkeyPatch, *failing: int) -> None:
    """Make those ``fsync`` calls fail, counting from 1: the temp file's is first."""
    real, calls = os.fsync, [0]

    def fsync(fd: int) -> None:
        calls[0] += 1
        if calls[0] in failing:
            raise OSError(errno.ENOSPC, "No space left on device")
        real(fd)

    monkeypatch.setattr("chief.private_file.os.fsync", fsync)


@pytest.mark.parametrize("damaged", [False, True])
def test_a_failed_in_place_write_puts_the_old_bytes_back(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, damaged: bool
) -> None:
    path = tmp_path / "file"
    path.write_bytes(OLD)
    inode = path.stat().st_ino
    fail_syncs(monkeypatch, *((2, 3) if damaged else (2,)))

    with pytest.raises(OSError, match="No space left") as raised:
        write_private(path, NEW, 0o600, in_place=True)

    assert isinstance(raised.value, DamagedFile) == damaged
    assert ("may be damaged" in str(raised.value)) == damaged
    assert path.read_bytes() == OLD and path.stat().st_ino == inode
    assert os.listdir(tmp_path) == ["file"]


def test_a_temp_file_deleted_meanwhile_does_not_fail_a_done_write(
    tmp_path: Path,
) -> None:
    path = tmp_path / "file"
    path.write_bytes(OLD)

    # The shell can delete it, from a folder it writes.
    write_private(path, NEW, 0o600, check=Path.unlink, in_place=True)

    assert path.read_bytes() == NEW
