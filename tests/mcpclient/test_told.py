"""Where chief keeps the names it has told the owner about."""

from pathlib import Path

import pytest

from chief.mcpclient.told import ToldNames


def test_the_names_told_are_kept(tmp_path: Path) -> None:
    ToldNames(tmp_path / "told.json").add("a")
    assert "a" in ToldNames(tmp_path / "told.json")


@pytest.mark.parametrize("content", ["nonsense", '{"a": 1}'])
def test_an_unreadable_file_names_no_one(content: str, tmp_path: Path) -> None:
    (tmp_path / "told.json").write_text(content)
    assert "a" not in ToldNames(tmp_path / "told.json")
