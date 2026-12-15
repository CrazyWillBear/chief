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
        # What makes the instance's git run code.
        *(tmp_path / ".git" / name for name in ("config", "hooks", "info")),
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
