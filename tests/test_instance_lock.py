"""Single-instance flock: a second daemon on the same data dir is refused."""

import os
from collections.abc import Callable
from pathlib import Path

import pytest

from chief.instance_lock import AlreadyRunning, acquire_instance_lock


def test_second_acquire_is_refused(tmp_path: Path) -> None:
    lock = tmp_path / "chief.lock"
    held = acquire_instance_lock(lock)
    with pytest.raises(AlreadyRunning):
        acquire_instance_lock(lock)
    held.close()


def test_release_lets_the_next_acquire_succeed(tmp_path: Path) -> None:
    lock = tmp_path / "chief.lock"
    first = acquire_instance_lock(lock)
    first.close()  # a dead daemon's fd closing drops the lock
    second = acquire_instance_lock(lock)  # must not raise
    second.close()


def test_creates_the_data_dir(tmp_path: Path) -> None:
    lock = tmp_path / "data" / "chief.lock"
    held = acquire_instance_lock(lock)
    assert lock.exists()
    held.close()


def _link(lock: Path, other: Path) -> None:
    lock.symlink_to(other)


def _second_name(lock: Path, other: Path) -> None:
    lock.hardlink_to(other)


def _pipe(lock: Path, other: Path) -> None:
    os.mkfifo(lock)


def _folder(lock: Path, other: Path) -> None:
    lock.mkdir()


@pytest.mark.parametrize("put", [_link, _second_name, _pipe, _folder])
def test_what_is_no_lock_file_is_moved_aside_untouched(
    tmp_path: Path, put: Callable[[Path, Path], None]
) -> None:
    """Emptying the lock must never empty another file, nor opening it hang."""
    config, lock = tmp_path / "config.yaml", tmp_path / "chief.lock"
    config.write_text("gate: {}\n")
    put(lock, config)
    held = acquire_instance_lock(lock)
    assert config.read_text() == "gate: {}\n"
    held.write("boot")
    held.flush()
    assert lock.read_text() == "boot" and lock.lstat().st_nlink == 1
    with pytest.raises(AlreadyRunning):
        acquire_instance_lock(lock)
    held.close()
