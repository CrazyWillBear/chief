"""Moving an old instance's database into the folder the shell can't write."""

import os
import shutil
import sqlite3
from contextlib import closing
from pathlib import Path

import pytest

from chief.persistence.state_dir import (
    adopt_old_records,
    database_file,
    enter_state_dir,
    state_dir,
)

RECORD = "inflight.json"


def _write(path: Path, *values: str, journal_mode: str = "delete") -> None:
    with closing(sqlite3.connect(path)) as conn, conn:
        conn.execute(f"PRAGMA journal_mode={journal_mode}")
        conn.execute("CREATE TABLE IF NOT EXISTS t (v TEXT)")
        conn.executemany("INSERT INTO t VALUES (?)", [(v,) for v in values])


def _values(path: Path) -> list[str]:
    with closing(sqlite3.connect(path)) as conn:
        return [v for (v,) in conn.execute("SELECT v FROM t")]


@pytest.fixture
def old(tmp_path: Path) -> Path:
    """An old-layout database, with an in-flight record beside it."""
    path = tmp_path / "chief.db"
    _write(path, "kept")
    (tmp_path / RECORD).write_text("{}")
    return path


@pytest.mark.parametrize("journal_mode", ["delete", "wal"])
def test_old_layout_moves_with_its_rows(tmp_path: Path, journal_mode: str) -> None:
    old = tmp_path / "chief.db"
    _write(old, "kept", journal_mode=journal_mode)
    old.chmod(0o600)
    (tmp_path / RECORD).write_text("{}")
    (tmp_path / "memory").mkdir()

    new = enter_state_dir(old, (RECORD,))

    assert new == database_file(old) == tmp_path / "state" / "chief.db"
    assert _values(new) == ["kept"]
    assert new.stat().st_mode & 0o777 == 0o600
    assert (state_dir(old) / RECORD).read_text() == "{}"
    assert (tmp_path / "memory").is_dir()


def test_a_reverted_release_still_finds_everything(old: Path) -> None:
    new = enter_state_dir(old, (RECORD,))

    _write(old, "written by the old release")  # which opens the old path

    assert _values(new) == ["kept", "written by the old release"]
    assert (old.parent / RECORD).read_text() == "{}"
    assert enter_state_dir(old, (RECORD,)) == new
    assert _values(new) == ["kept", "written by the old release"]


def test_a_hot_journal_is_rolled_back_not_lost(tmp_path: Path) -> None:
    source, old = tmp_path / "source.db", tmp_path / "chief.db"
    _write(source, *["kept"] * 20_000)
    with closing(sqlite3.connect(source)) as conn:
        # A tiny cache spills uncommitted pages to the file, as a crash leaves it.
        conn.execute("PRAGMA cache_size=1")
        conn.execute("UPDATE t SET v = 'half-written'")
        shutil.copy(source, old)
        shutil.copy(f"{source}-journal", f"{old}-journal")

    assert set(_values(enter_state_dir(old))) == {"kept"}


@pytest.mark.parametrize("dies_at", [1, 2, 3])
def test_a_crash_part_way_is_finished_by_the_next_boot(
    old: Path, monkeypatch: pytest.MonkeyPatch, dies_at: int
) -> None:
    real, calls = os.replace, 0

    def dying(source: Path, target: Path) -> None:
        nonlocal calls
        calls += 1
        if calls == dies_at:
            raise KeyboardInterrupt
        real(source, target)

    with monkeypatch.context() as patched:
        patched.setattr(os, "replace", dying)
        with pytest.raises(KeyboardInterrupt):
            enter_state_dir(old, (RECORD,))
    assert _values(old) == ["kept"]

    new = enter_state_dir(old, (RECORD,))

    assert _values(new) == ["kept"]
    assert (new.parent / RECORD).read_text() == "{}"


def test_files_planted_at_the_old_paths_are_never_read(
    old: Path, caplog: pytest.LogCaptureFixture
) -> None:
    # The shell can still write the data dir itself.
    new = enter_state_dir(old, (RECORD,))
    old.unlink()
    _write(old, "planted")
    (old.parent / RECORD).unlink()
    (old.parent / RECORD).write_text('{"planted": 1}')

    enter_state_dir(old, (RECORD,))

    assert _values(new) == ["kept"]
    assert (new.parent / RECORD).read_text() == "{}"
    assert "not used" in caplog.text


def test_a_planted_folder_does_not_stop_boot(old: Path) -> None:
    new = enter_state_dir(old)
    old.unlink()
    (old.parent / "chief.db-link").mkdir()
    assert _values(enter_state_dir(old)) == ["kept"]
    assert new.exists()


def test_a_database_linked_from_elsewhere_is_brought_in(tmp_path: Path) -> None:
    (tmp_path / "disk").mkdir()
    (tmp_path / "data").mkdir()
    _write(tmp_path / "disk" / "real.db", "kept")
    old = tmp_path / "data" / "chief.db"
    old.symlink_to("../disk/real.db")

    assert _values(enter_state_dir(old)) == ["kept"]


def test_an_unreachable_old_database_stops_boot(tmp_path: Path) -> None:
    # An unmounted disk must not look like a fresh install.
    old = tmp_path / "chief.db"
    old.symlink_to(tmp_path / "unmounted" / "real.db")
    with pytest.raises(sqlite3.OperationalError):
        enter_state_dir(old)
    assert not database_file(old).exists()


def test_a_fresh_install_and_a_reset_start_empty(old: Path, tmp_path: Path) -> None:
    fresh = tmp_path / "fresh" / "chief.db"
    assert not enter_state_dir(fresh).exists()
    assert state_dir(fresh).is_dir()

    enter_state_dir(old).unlink()  # the owner starts over
    assert not enter_state_dir(old).exists()


def test_a_linked_state_dir_stops_boot(old: Path, tmp_path: Path) -> None:
    (tmp_path / "elsewhere").mkdir()
    (tmp_path / "state").symlink_to(tmp_path / "elsewhere")
    with pytest.raises(RuntimeError, match="symlink"):
        enter_state_dir(old)
    assert _values(old) == ["kept"]


def test_records_an_older_release_saved_replace_the_stale_ones(old: Path) -> None:
    new = enter_state_dir(old, (RECORD,))
    record = old.parent / RECORD
    # The older release renames a new file over the link.
    (old.parent / "tmp").write_text('{"newer": 1}')
    os.replace(old.parent / "tmp", record)

    for _ in range(2):  # a crash after it can repeat it
        adopt_old_records(old, (RECORD,))
        assert (new.parent / RECORD).read_text() == '{"newer": 1}'
        assert record.is_symlink()
    assert _values(new) == ["kept"]


@pytest.mark.parametrize("found", ["link", "missing", "folder", "foreign link"])
def test_with_no_file_from_an_older_release_the_record_stands(
    old: Path, found: str
) -> None:
    new = enter_state_dir(old, (RECORD,))
    record = old.parent / RECORD
    if found != "link":
        record.unlink()
    if found == "folder":
        record.mkdir()
    if found == "foreign link":
        (old.parent / "other").write_text("other")
        record.symlink_to("other")

    adopt_old_records(old, (RECORD,))

    assert (new.parent / RECORD).read_text() == "{}"


def test_an_unreadable_old_record_does_not_stop_boot(
    old: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    new = enter_state_dir(old, (RECORD,))
    (old.parent / RECORD).unlink()
    (old.parent / RECORD).write_text("theirs")

    def refuse(*_: object) -> None:
        raise PermissionError("no")

    monkeypatch.setattr(shutil, "copyfile", refuse)
    adopt_old_records(old, (RECORD,))
    assert (new.parent / RECORD).read_text() == "{}"
    assert "could not take in" in caplog.text


def test_before_the_move_there_is_nothing_to_adopt(old: Path) -> None:
    adopt_old_records(old, (RECORD,))
    assert not state_dir(old).exists()
