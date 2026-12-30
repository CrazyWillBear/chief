"""Keep installer tests off the machine's own account record."""

from pathlib import Path

import pytest

from chief.install import record as account_record


@pytest.fixture(autouse=True)
def record(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Move the sealed account record under tmp_path; it does not exist yet."""
    path = tmp_path / "sealed" / "account"
    monkeypatch.setattr(
        account_record,
        "_RECORD_PATHS",
        {"linux": path, "darwin": tmp_path / "Application Support" / "account"},
    )
    return path
