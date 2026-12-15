"""Which paths boot hands the shell sandbox as read-only."""

import logging
from pathlib import Path

import pytest

from chief.boot.tools import prepare_read_only
from chief.config import Config
from chief.config_history import HISTORY_DIR
from chief.home import code_dir


def test_prepare_read_only(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    config = Config()
    data = tmp_path / config.db_path.parent

    paths = prepare_read_only(config, tmp_path)

    directories = (
        tmp_path / config.classifiers_dir,
        tmp_path / "data" / "packages",
        tmp_path / "packages",
        # The config snapshots the owner restores from.
        data / HISTORY_DIR,
    )
    assert set(paths) == {
        code_dir(),
        *directories,
        data / "gate_approved.json",
        code_dir() / "packages",
        # The instance's whole git repo: only the daemon writes it.
        tmp_path / ".git",
    }
    assert all(d.is_dir() for d in directories)
    assert (data / "gate_approved.json").read_text() == "[]"
    assert not (tmp_path / "config.yaml").exists()
    assert "config.yaml" in caplog.text


def test_prepare_read_only_keeps_what_is_there(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.WARNING)
    (tmp_path / "config.yaml").write_text("a: 1\n")
    (tmp_path / "data").mkdir()
    (tmp_path / "data" / "gate_approved.json").write_text('["shell"]')
    config = Config(packages_dir=Path("gone"))

    paths = prepare_read_only(config, tmp_path)

    assert tmp_path / "config.yaml" in paths
    assert tmp_path / "gone" not in paths
    assert (tmp_path / "data" / "gate_approved.json").read_text() == '["shell"]'
    assert not caplog.records


def test_prepare_read_only_walls_a_git_file_as_it_is(tmp_path: Path) -> None:
    (tmp_path / ".git").write_text("gitdir: /elsewhere\n")
    assert tmp_path / ".git" in prepare_read_only(Config(), tmp_path)
    assert (tmp_path / ".git").read_text() == "gitdir: /elsewhere\n"
