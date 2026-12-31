"""Chief keeps its own files in its private folder, across upgrade and revert."""

import os
from pathlib import Path

import pytest

from chief.persistence import private_files
from chief.persistence.private_files import hand_back, take_over

CURSOR = private_files.IMESSAGE_CURSOR
#: Every file an older release kept beside the database, and in ``data/``.
BESIDE_DB = (
    CURSOR,
    f"{CURSOR}.base",
    f"{CURSOR}.owner",
    f"{CURSOR}.owner.base",
    private_files.SUBAGENT_NOTICES,
    private_files.MONITOR_SEEN,
    private_files.STALE_COPIES,
    private_files.LEFT_BEHIND_TOLD,
    private_files.SANDBOX_STATUS,
    private_files.MCP_START_NOTIFIED,
    private_files.MCP_OAUTH_NOTIFIED,
)
IN_DATA = (private_files.RESTART_NOTICE, private_files.UPDATE_STATUS)
DB = Path("store/chief.db")


def _write(path: Path, text: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)
    return path


def _old(root: Path, name: str) -> Path:
    return root / ("data" if name in IN_DATA else "store") / name


@pytest.mark.parametrize("name", [*BESIDE_DB, *IN_DATA])
def test_an_old_file_moves_in_once_whole(tmp_path: Path, name: str) -> None:
    old = _write(_old(tmp_path, name), "41")
    os.utime(old, (1000.0, 1000.0))

    take_over(DB, tmp_path)

    new = tmp_path / "store" / "state" / name
    assert new.read_text() == "41"
    assert new.stat().st_mtime == 1000.0  # an unreadable cursor resumes by it
    assert not old.exists()


def test_what_turns_up_later_is_not_taken(tmp_path: Path) -> None:
    take_over(DB, tmp_path)
    old = _write(_old(tmp_path, CURSOR), "41")

    take_over(DB, tmp_path)

    assert not (tmp_path / "store/state" / CURSOR).exists()
    assert old.read_text() == "41"


def test_an_old_file_wins_over_a_leftover(tmp_path: Path) -> None:
    # Until the take-over is marked done, the older release's file is the live one.
    new = _write(tmp_path / "store/state" / CURSOR, "41")
    old = _write(_old(tmp_path, CURSOR), "50")

    take_over(DB, tmp_path)

    assert new.read_text() == "50"
    assert not old.exists()


def test_only_a_regular_file_is_taken(tmp_path: Path) -> None:
    other = _write(tmp_path / "other", "41")
    link, pipe, folder = (_old(tmp_path, n) for n in BESIDE_DB[:3])
    link.parent.mkdir()
    link.symlink_to(other)
    os.mkfifo(pipe)
    folder.mkdir()

    take_over(DB, tmp_path)

    assert [p.name for p in (tmp_path / "store/state").iterdir()] == ["taken-over"]
    assert other.read_text() == "41" and link.is_symlink()


def test_a_copy_that_fails_is_tried_again(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    old = _write(_old(tmp_path, CURSOR), "41")

    def full(*args: object) -> None:
        raise OSError("disk full")

    with monkeypatch.context() as broken:
        broken.setattr(private_files, "copy_whole", full)
        with pytest.raises(OSError, match="disk full"):
            take_over(DB, tmp_path)
    assert old.exists()

    take_over(DB, tmp_path)
    assert (tmp_path / "store/state" / CURSOR).read_text() == "41"


@pytest.mark.parametrize("name", [private_files.MONITOR_SEEN, *BESIDE_DB[:4]])
def test_only_an_unreadable_read_position_stops_the_take_over(
    tmp_path: Path, name: str
) -> None:
    unreadable = _write(_old(tmp_path, name), "41")
    unreadable.chmod(0)
    other = _write(_old(tmp_path, private_files.UPDATE_STATUS), "{}")

    if name.startswith(CURSOR):
        with pytest.raises(PermissionError):
            take_over(DB, tmp_path)
        assert not (tmp_path / "store/state/taken-over").exists()
    else:
        take_over(DB, tmp_path)
        assert (tmp_path / "store/state" / private_files.UPDATE_STATUS).exists()
        assert not other.exists()
    assert unreadable.exists()


def test_a_hand_back_returns_each_file_and_the_next_upgrade_takes_the_newer(
    tmp_path: Path,
) -> None:
    for name in (*BESIDE_DB, *IN_DATA):
        _write(_old(tmp_path, name), "41")
    take_over(DB, tmp_path)

    hand_back(DB, tmp_path)

    for name in (*BESIDE_DB, *IN_DATA):
        assert _old(tmp_path, name).read_text() == "41"
        assert not (tmp_path / "store/state" / name).exists()
    _write(_old(tmp_path, CURSOR), "90")  # the older release read on
    take_over(DB, tmp_path)
    assert (tmp_path / "store/state" / CURSOR).read_text() == "90"


def test_a_hand_back_goes_on_past_a_path_in_the_way(tmp_path: Path) -> None:
    _write(tmp_path / "store/state" / CURSOR, "41")
    _write(tmp_path / "store/state" / private_files.MONITOR_SEEN, "{}")
    (_old(tmp_path, CURSOR) / "in-the-way").mkdir(parents=True)

    hand_back(DB, tmp_path)

    assert _old(tmp_path, private_files.MONITOR_SEEN).read_text() == "{}"


@pytest.mark.parametrize("keep", [True, False])
def test_a_hand_back_removes_what_is_no_file_or_folder(
    tmp_path: Path, keep: bool
) -> None:
    other = _write(tmp_path / "other", "kept")
    link, pipe, folder = (
        _old(tmp_path, n) for n in (CURSOR, private_files.RESTART_NOTICE, IN_DATA[1])
    )
    link.parent.mkdir()
    link.symlink_to(other)
    pipe.parent.mkdir()
    os.mkfifo(pipe)
    folder.mkdir()

    hand_back(DB, tmp_path, keep=keep)

    assert not os.path.lexists(link) and not pipe.exists()
    assert folder.is_dir() and other.read_text() == "kept"


def test_a_hand_back_that_keeps_copies_through_no_link(tmp_path: Path) -> None:
    other = _write(tmp_path / "other", "kept")
    new = _write(tmp_path / "store/state" / CURSOR, "41")
    os.utime(new, (1000.0, 1000.0))
    marker = _write(tmp_path / "store/state/taken-over", "")
    _old(tmp_path, CURSOR).symlink_to(other)

    hand_back(DB, tmp_path, keep=True)

    old = _old(tmp_path, CURSOR)
    assert not old.is_symlink() and old.read_text() == "41"
    assert old.stat().st_mtime == 1000.0
    assert new.read_text() == "41" and marker.exists()
    assert other.read_text() == "kept"
