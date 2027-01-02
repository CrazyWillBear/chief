"""The owner's edit of an Instructions.md: what is saved, and what is refused."""

from pathlib import Path

import pytest

from chief.persistence.instructions_edit import (
    InstructionsError,
    replace_instructions,
)
from chief.persistence.session_files import SESSION_INSTRUCTIONS_MAX_CHARS

CAP = SESSION_INSTRUCTIONS_MAX_CHARS


def test_a_save_makes_the_folder_replaces_the_text_and_can_clear_it(
    tmp_path: Path,
) -> None:
    path = tmp_path / "chat" / "Instructions.md"
    replace_instructions(path, "  Be brief.  ", "")
    assert path.read_text() == "Be brief.\n"
    replace_instructions(path, "", "Be brief.")
    assert path.read_text() == ""


def test_a_file_changed_since_it_was_read_is_kept(tmp_path: Path) -> None:
    path = tmp_path / "Instructions.md"
    path.write_text("Theirs.\n")
    with pytest.raises(InstructionsError, match="changed since"):
        replace_instructions(path, "Mine.", "Old.")
    assert path.read_text() == "Theirs.\n"


def test_the_same_save_sent_twice_goes_through(tmp_path: Path) -> None:
    path = tmp_path / "Instructions.md"
    replace_instructions(path, "Mine.", "")
    replace_instructions(path, "Mine.", "")
    assert path.read_text() == "Mine.\n"


def test_text_over_the_cap_is_refused_and_at_the_cap_is_kept(tmp_path: Path) -> None:
    path = tmp_path / "Instructions.md"
    with pytest.raises(InstructionsError, match=str(CAP)):
        replace_instructions(path, "x" * (CAP + 1), "")
    assert not path.exists()
    replace_instructions(path, "x" * CAP, "")
    assert path.read_text() == "x" * CAP + "\n"


def test_a_text_over_the_cap_may_replace_one_no_shorter(tmp_path: Path) -> None:
    path = tmp_path / "Instructions.md"
    long = "o" * (CAP + 10)
    path.write_text(f"{long}\n")
    same, longer = "x" * (CAP + 10), "y" * (CAP + 11)
    replace_instructions(path, same, long)
    with pytest.raises(InstructionsError, match=str(CAP + 10)):
        replace_instructions(path, longer, same)
    assert path.read_text() == f"{same}\n"


def test_a_file_that_cannot_be_read_is_kept(tmp_path: Path) -> None:
    path = tmp_path / "Instructions.md"
    path.write_bytes(b"\xff\xfe")
    with pytest.raises(InstructionsError, match="could not be read"):
        replace_instructions(path, "Mine.", "")
    assert path.read_bytes() == b"\xff\xfe"


def test_a_linked_file_is_kept(tmp_path: Path) -> None:
    target = tmp_path / "target.md"
    target.write_text("Theirs.\n")
    path = tmp_path / "Instructions.md"
    path.symlink_to(target)
    with pytest.raises(InstructionsError, match="symlink"):
        replace_instructions(path, "Mine.", "")
    assert path.is_symlink()
    assert target.read_text() == "Theirs.\n"


def test_nothing_is_written_through_a_link(tmp_path: Path) -> None:
    target = tmp_path / "target"
    target.mkdir()
    (tmp_path / "chat").symlink_to(target)
    with pytest.raises(OSError, match="symlink"):
        replace_instructions(tmp_path / "chat" / "Instructions.md", "Mine.", "")
    assert list(target.iterdir()) == []
