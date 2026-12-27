"""Install the bundled auto-mode package for a test that boots the real app."""

import shutil
from pathlib import Path

import pytest

from chief.home import code_dir

PACKAGE = code_dir() / "packages" / "auto-tool-approval"
JUDGE_FILE = "tool-approval.md"


def install_auto_mode(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Copy the judge file in and record the install; the classifiers dir."""
    classifiers = tmp_path / "cls"
    classifiers.mkdir()
    shutil.copy(PACKAGE / "classifiers" / JUDGE_FILE, classifiers)
    installed = tmp_path / "installed.yaml"
    installed.write_text("auto-tool-approval:\n  source: bundled\n")
    monkeypatch.setattr("chief.boot.hooks.INSTALLED_REGISTRY", installed)
    return classifiers
