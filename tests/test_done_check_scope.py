"""The done-check's mypy scope leaves untracked instance data alone.

A dev clone run as its own instance holds ``skills/``: untracked instance data
seeded from ``core-skills/`` plus whatever packages installed (their scripts are
type-checked in their own repo). If mypy walks it, one package's script can turn
the done-check red.
"""

import tomllib
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def test_mypy_excludes_untracked_instance_dirs() -> None:
    config = tomllib.loads((ROOT / "pyproject.toml").read_text())
    exclude = config["tool"]["mypy"]["exclude"]
    for instance_dir in ("data", "skills"):
        assert f"/{instance_dir}/" in (ROOT / ".gitignore").read_text()
        assert f"^{instance_dir}/" in exclude
