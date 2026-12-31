"""The writer of chief's lists of names."""

import os
import stat
from collections.abc import Callable
from pathlib import Path

import pytest

from chief.gate_store import save_approved


def mode(path: Path) -> int:
    return stat.S_IMODE(path.stat().st_mode)


def test_a_save_replaces_the_file_there_is_and_keeps_its_mode(
    tmp_path: Path,
) -> None:
    path = tmp_path / "names.json"
    path.write_text("[]")
    path.chmod(0o640)
    old = path.stat().st_ino

    save_approved({"b", "a"}, path)

    assert path.read_text() == '["a", "b"]'
    assert mode(path) == 0o640
    assert path.stat().st_ino != old
    assert list(tmp_path.iterdir()) == [path]


def test_a_new_file_is_private(tmp_path: Path) -> None:
    path = tmp_path / "new" / "names.json"
    save_approved({"a"}, path)
    assert mode(path) == 0o600


def test_a_link_swapped_in_during_a_save_is_replaced(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    target, path = tmp_path / "other", tmp_path / "names.json"
    target.write_text("keep")
    path.write_text("[]")
    fsync = os.fsync

    def swap(fd: int) -> None:
        monkeypatch.setattr(os, "fsync", fsync)
        path.unlink()
        path.symlink_to(target)
        fsync(fd)

    monkeypatch.setattr(os, "fsync", swap)

    save_approved({"a"}, path)

    assert not path.is_symlink()
    assert path.read_text() == '["a"]'
    assert target.read_text() == "keep"


@pytest.mark.parametrize("target_exists", [True, False])
def test_a_link_is_not_written(
    target_exists: bool, tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    target, path = tmp_path / "other", tmp_path / "names.json"
    if target_exists:
        target.write_text("keep")
    path.symlink_to(target)

    save_approved({"a"}, path)

    assert path.is_symlink()
    assert target.exists() == target_exists
    assert not target_exists or target.read_text() == "keep"
    assert "not a regular file" in caplog.text


@pytest.mark.parametrize("make", [Path.mkdir, os.mkfifo])
def test_only_a_regular_file_is_written(
    make: Callable[[Path], object], tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    path = tmp_path / "names.json"
    make(path)

    save_approved({"a"}, path)

    assert not path.is_file()
    assert "not a regular file" in caplog.text
