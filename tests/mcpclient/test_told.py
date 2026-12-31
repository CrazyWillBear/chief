"""Where chief keeps the names it has told the owner about."""

from pathlib import Path

import pytest

from chief.mcpclient.told import ToldNames, private_names

NAME = "told.json"


def test_the_names_saved_in_the_data_dir_are_brought_in_once(tmp_path: Path) -> None:
    old = tmp_path / NAME
    old.write_text('["a"]')

    path = private_names(tmp_path / "chief.db", NAME)

    assert path == tmp_path / "state" / NAME
    assert "a" in ToldNames(path)

    old.write_text('["b"]')
    again = private_names(tmp_path / "chief.db", NAME)
    assert "b" not in ToldNames(again)


def test_a_file_that_turns_up_later_is_not_taken(tmp_path: Path) -> None:
    private_names(tmp_path / "chief.db", NAME)
    (tmp_path / NAME).write_text('["a"]')

    assert "a" not in ToldNames(private_names(tmp_path / "chief.db", NAME))


def test_a_link_in_the_data_dir_is_not_taken(tmp_path: Path) -> None:
    (tmp_path / "other").write_text('["a"]')
    (tmp_path / NAME).symlink_to(tmp_path / "other")

    path = private_names(tmp_path / "chief.db", NAME)

    assert "a" not in ToldNames(path)


@pytest.mark.parametrize("content", ["nonsense", '{"a": 1}'])
def test_an_unreadable_old_file_brings_in_nothing(content: str, tmp_path: Path) -> None:
    (tmp_path / NAME).write_text(content)
    assert "a" not in ToldNames(private_names(tmp_path / "chief.db", NAME))
