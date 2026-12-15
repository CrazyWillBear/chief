"""Which paths boot hands the shell sandbox as read-only."""

import logging
from pathlib import Path

import pytest

from chief.boot.tools import core_rules, prepare_read_only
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


def test_core_rules_cover_safety_files_and_private_dirs(tmp_path: Path) -> None:
    config = Config(
        imessage_owner_handles=("+15551234567", " "),
        gate_always_ask=("vault_rotate",),
    )
    read_only = prepare_read_only(config, tmp_path)
    blocked = (tmp_path / "keys",)

    rules = core_rules(config, tmp_path, read_only, blocked, shell_offline=True)

    assert rules.instance == tmp_path
    assert {
        tmp_path / "config.yaml",  # floor even before it exists
        tmp_path / "classifiers",
        tmp_path / "data" / "gate_approved.json",
        code_dir(),
        code_dir() / "packages",
    } <= set(rules.floor_paths)
    assert set(rules.private) == {tmp_path / "secrets", *blocked, tmp_path / ".git"}
    assert set(rules.housekeeping) == {
        tmp_path / "skills",
        tmp_path / "agents",
        tmp_path / "data" / "memory",
        tmp_path / "data" / "system.md",
        tmp_path / "data" / "contacts.yaml",
    }
    assert rules.owner_handles == {"15551234567"}
    assert rules.always_ask == {"vault_rotate"}
    assert rules.shell_offline
