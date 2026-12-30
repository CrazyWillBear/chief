"""An "always" answer is saved into config.yaml's ``gate.approved``."""

from pathlib import Path

import pytest

from chief.boot.wiring import build_gate
from chief.config import load_config
from chief.gate_cards import RuleNotSaved
from chief.gate_store import APPROVED_NAME

CONFIG = """\
# mine
gate:
  approved:
  - send_email  # trusted
  never: [rm_rf]
web_port: 8131
"""


def test_allow_always_adds_the_rule_to_config_yaml(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    path = tmp_path / "config.yaml"
    path.write_text(CONFIG)
    gate = build_gate(load_config(path), config_path=path)
    gate.allow_always("shell: git push")
    gate.allow_always("shell: git push")
    written = path.read_text()
    assert "# mine" in written and "# trusted" in written
    assert load_config(path).gate_approved == ("send_email", "shell: git push")
    assert "shell: git push" in gate.policy.approved
    assert not (load_config(path).db_path.parent / APPROVED_NAME).exists()


def test_a_config_that_cannot_be_written_applies_no_rule(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.chdir(tmp_path)
    path = tmp_path / "config.yaml"
    config = load_config(path)
    path.write_text("gate: {}\ngate: {}\n")
    gate = build_gate(config, config_path=path)
    with pytest.raises(RuleNotSaved):
        gate.allow_always("send_email")
    assert "send_email" not in gate.policy.approved
    assert "could not save" in caplog.text
    assert path.read_text() == "gate: {}\ngate: {}\n"


def test_rules_in_the_old_approved_file_still_load(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    config = load_config(tmp_path / "config.yaml")
    old = config.db_path.parent / APPROVED_NAME
    old.parent.mkdir(parents=True)
    old.write_text('["send_email"]')
    gate = build_gate(config)
    assert "send_email" in gate.policy.approved
