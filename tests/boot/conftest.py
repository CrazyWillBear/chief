"""Boot writes ``data/`` relative to the working directory.

Each boot test runs in its own folder, so the checkout's ``data/`` stays clean.
"""

from pathlib import Path

import pytest


@pytest.fixture(autouse=True)
def _boot_in_a_temp_folder(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    folder = tmp_path / "cwd"
    folder.mkdir()
    monkeypatch.chdir(folder)
