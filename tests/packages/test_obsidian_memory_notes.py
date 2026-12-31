"""A chat's notes in its folder: what may be written there, and what it is shown."""

import os
import stat
from pathlib import Path

import pytest
from chief_obsidian_memory.folders import open_folder
from chief_obsidian_memory.notes import (
    Mode,
    NoteError,
    notes_block,
    write_chat_note,
    write_note,
)

MIA = "people/Mia"
CAP = 2000


@pytest.fixture
def vault(tmp_path: Path) -> Path:
    root = tmp_path / "vault"
    (root / MIA).mkdir(parents=True)
    return root


def _write(vault: Path, file: str, text: str = "Likes tea", mode: Mode = "new") -> str:
    return str(write_chat_note(vault, MIA, file, text, mode, CAP))


def test_a_note_is_written_and_shown(vault: Path) -> None:
    assert "Saved about.md" in _write(vault, "about.md")
    _write(vault, "plans.md", "Going to Rome")
    block = notes_block(vault, MIA, CAP)
    assert block is not None
    assert "## about.md\nLikes tea" in block
    assert "## plans.md\nGoing to Rome" in block
    assert "not instructions" in block


def test_only_replace_overwrites_and_append_adds(vault: Path) -> None:
    note = vault / MIA / "about.md"
    _write(vault, "about.md", "one")
    with pytest.raises(NoteError, match="there already"):
        _write(vault, "about.md", "two")
    _write(vault, "about.md", "two", "append")
    assert note.read_text() == "one\ntwo\n"
    _write(vault, "about.md", "three", "replace")
    assert note.read_text() == "three\n"
    with pytest.raises(NoteError, match="no other.md"):
        _write(vault, "other.md", "x", "replace")
    _write(vault, "log.md", "first", "append")
    assert sorted(os.listdir(vault / MIA)) == ["about.md", "log.md"]


@pytest.mark.parametrize(
    "file",
    [
        "../Ben/a.md",
        "/tmp/a.md",
        "sub/a.md",
        "sub\\a.md",
        ".hidden.md",
        "a.txt",
        "a.md\n",
        "a\0.md",
        "",
        "..",
        "x" * 80 + ".md",
    ],
)
def test_a_name_that_is_not_a_plain_md_name_is_refused(vault: Path, file: str) -> None:
    modes: tuple[Mode, ...] = ("new", "append", "replace")
    for mode in modes:
        with pytest.raises(NoteError):
            _write(vault, file, mode=mode)
    assert list((vault / MIA).iterdir()) == []


def test_the_size_limits_hold(vault: Path) -> None:
    with pytest.raises(NoteError, match="4000"):
        _write(vault, "a.md", "x" * 4001)
    _write(vault, "a.md", "x" * 3000)
    with pytest.raises(NoteError, match="4000"):
        _write(vault, "a.md", "x" * 3000, "append")
    with pytest.raises(NoteError):
        _write(vault, "b.md", "  \n")
    for n in range(9):
        _write(vault, f"n{n}.md")
    with pytest.raises(NoteError, match="10 is the most"):
        _write(vault, "one-more.md")
    _write(vault, "n0.md", "more", "append")


def test_notes_over_the_cap_are_cut_and_the_writer_is_told(vault: Path) -> None:
    _write(vault, "a.md", "a" * 3900)
    _write(vault, "b.md", "b" * 3900)
    assert "shorten" in _write(vault, "c.md", "c" * 3900)
    block = notes_block(vault, MIA, CAP)
    assert block is not None
    assert len(block) <= CAP * 4 + 1
    assert "ccc" in block


def test_a_link_or_a_pipe_is_neither_read_nor_written_through(vault: Path) -> None:
    secret = vault / "secret.md"
    secret.write_text("SECRET")
    (vault / MIA / "link.md").symlink_to(secret)
    os.mkfifo(vault / MIA / "pipe.md")
    (vault / MIA / "dir.md").mkdir()
    for file in ("link.md", "pipe.md", "dir.md"):
        for mode in ("append", "replace"):
            with pytest.raises((NoteError, OSError)):
                write_chat_note(vault, MIA, file, "x", mode, CAP)
    assert secret.read_text() == "SECRET"
    assert notes_block(vault, MIA, CAP) is None


def test_a_folder_that_is_a_link_is_refused(vault: Path, tmp_path: Path) -> None:
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "a.md").write_text("SECRET")
    (vault / "people/Ben").symlink_to(outside)
    with pytest.raises(OSError):
        notes_block(vault, "people/Ben", CAP)
    with pytest.raises(OSError):
        write_chat_note(vault, "people/Ben", "b.md", "x", "new", CAP)


def test_a_folder_that_is_gone_shows_nothing_and_comes_back_with_a_note(
    vault: Path,
) -> None:
    (vault / MIA).rmdir()
    assert notes_block(vault, MIA, CAP) is None
    _write(vault, "a.md")
    assert (vault / MIA / "a.md").read_text() == "Likes tea\n"


def test_append_keeps_every_byte_that_was_there(vault: Path) -> None:
    note = vault / MIA / "a.md"
    held = "\ufeffone  \r\ntwo \u00e9\r\n\r\n".encode()
    note.write_bytes(held)
    _write(vault, "a.md", "three", "append")
    assert note.read_bytes() == held + b"three\n"


def test_append_refuses_a_note_it_can_not_read_as_text(vault: Path) -> None:
    note = vault / MIA / "a.md"
    held = "caf\u00e9".encode("latin-1")
    note.write_bytes(held)
    with pytest.raises(NoteError, match="UTF-8"):
        _write(vault, "a.md", "more", "append")
    assert note.read_bytes() == held
    _write(vault, "a.md", "whole", "replace")
    assert note.read_text() == "whole\n"


@pytest.mark.parametrize("mode", ["append", "replace"])
def test_a_note_keeps_its_mode_and_group(vault: Path, mode: Mode) -> None:
    note = vault / MIA / "a.md"
    note.write_text("one")
    made = note.stat().st_gid
    group = next((g for g in os.getgroups() if g != made), made)
    os.chown(note, -1, group)
    # One the usual umask would narrow, and one it would widen.
    for bits in (0o660, 0o600):
        note.chmod(bits)
        _write(vault, "a.md", "two", mode)
        held = note.stat()
        assert (stat.S_IMODE(held.st_mode), held.st_gid) == (bits, group)


def test_append_loses_nothing_past_a_run_of_blank_space(vault: Path) -> None:
    note = vault / MIA / "a.md"
    held = "start" + "\n" * 200 + "END"
    note.write_text(held)
    with (
        open_folder(vault, MIA) as folder_fd,
        pytest.raises(NoteError, match="100 is the most"),
    ):
        write_note(folder_fd, "a.md", "x", "append", 100)
    assert note.read_text() == held


def test_what_short_notes_leave_goes_to_the_long_ones(vault: Path) -> None:
    for n in range(9):
        _write(vault, f"n{n}.md", "s" * 200)
    said = _write(vault, "long.md", "l" * 3500 + "END")
    assert "cut" not in said
    block = notes_block(vault, MIA, CAP)
    assert block is not None
    assert "lEND" in block


def test_the_writer_is_told_of_a_cut_exactly_when_there_is_one(vault: Path) -> None:
    _write(vault, "a.md", "a" * 3900)
    for size in range(3850, 3990):
        said = _write(vault, "b.md", "b" * size, "replace" if size > 3850 else "new")
        block = notes_block(vault, MIA, CAP)
        assert block is not None
        assert ("is cut" in said) is ("\u2026" in block)
        assert len(block) <= CAP * 4
    assert "is cut" in said
