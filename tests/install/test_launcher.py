"""The installed ``chief`` launcher: its header from install.sh, body refreshed."""

import asyncio
import contextlib
import os
import subprocess
from pathlib import Path
from typing import Any, cast

import pytest

from chief.entrypoint import accept_boot
from chief.home import code_dir
from chief.install.commands import main
from chief.install.launcher import BODY_SOURCE, MARKER, refresh_launcher

CODE = code_dir()  # the checkout this test runs from: the only one that may refresh
CURRENT = BODY_SOURCE.read_text()


def _launcher_text(repo: Path, body: str, uv: Path = Path("/no/uv")) -> str:
    """The launcher as install.sh writes it: a header, then the body."""
    header = "#!/usr/bin/env bash\nset -euo pipefail\n"
    return f'{header}REPO_DIR="{repo}"\nUV_BIN="{uv}"\n{body}'


def _installed(
    path: Path, body: str, uv: Path = Path("/no/uv"), repo: Path = CODE
) -> Path:
    path.write_text(_launcher_text(repo, body, uv))
    path.chmod(0o755)
    return path


def test_the_checkout_body_starts_with_the_marker() -> None:
    assert BODY_SOURCE.read_text().splitlines()[0] == MARKER


def test_refresh_puts_the_checkout_body_under_the_installed_header(
    tmp_path: Path,
) -> None:
    path = _installed(tmp_path / "chief", body=f"{MARKER}\necho old\n")

    assert refresh_launcher(path)

    assert path.read_text() == _launcher_text(CODE, CURRENT)


def test_a_launcher_from_another_checkout_is_left_alone(tmp_path: Path) -> None:
    path = _installed(
        tmp_path / "chief", body=f"{MARKER}\necho old\n", repo=tmp_path / "dev-clone"
    )
    before = path.read_text()

    assert not refresh_launcher(path)
    assert path.read_text() == before


def test_a_launcher_that_is_not_utf8_is_left_alone(tmp_path: Path) -> None:
    path = tmp_path / "chief"
    path.write_bytes(b"\xff\xfe\x00 not text\n")

    assert not refresh_launcher(path)
    assert path.read_bytes() == b"\xff\xfe\x00 not text\n"


def test_a_missing_checkout_body_leaves_the_launcher_alone(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = _installed(tmp_path / "chief", body=f"{MARKER}\necho old\n")
    before = path.read_text()
    monkeypatch.setattr("chief.install.launcher.BODY_SOURCE", tmp_path / "gone.sh")

    assert not refresh_launcher(path)
    assert path.read_text() == before


def test_a_refreshed_launcher_stays_executable(tmp_path: Path) -> None:
    path = _installed(tmp_path / "chief", body=f"{MARKER}\necho old\n")

    refresh_launcher(path)

    assert path.stat().st_mode & 0o777 == 0o755


def test_a_current_launcher_is_not_rewritten(tmp_path: Path) -> None:
    path = _installed(tmp_path / "chief", body=CURRENT)
    inode = path.stat().st_ino

    assert not refresh_launcher(path)
    assert path.stat().st_ino == inode


def test_no_launcher_means_nothing_to_refresh(tmp_path: Path) -> None:
    path = tmp_path / "chief"

    assert not refresh_launcher(path)
    assert not path.exists()


def test_a_launcher_without_the_marker_is_left_alone(tmp_path: Path) -> None:
    path = _installed(tmp_path / "chief", body="echo something else\n")
    before = path.read_text()

    assert not refresh_launcher(path)
    assert path.read_text() == before


def test_a_launcher_that_cannot_be_written_is_left_as_it_was(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = _installed(tmp_path / "chief", body=f"{MARKER}\necho old\n")
    before = path.read_text()

    def refuse(*_: object) -> None:
        raise PermissionError("read-only")

    monkeypatch.setattr("chief.install.launcher.os.replace", refuse)

    assert not refresh_launcher(path)
    assert path.read_text() == before
    assert list(tmp_path.iterdir()) == [path]  # no temp file left behind


def test_squad_and_session_hand_their_words_to_the_cli_unchanged(
    tmp_path: Path,
) -> None:
    fake_uv = tmp_path / "uv"
    fake_uv.write_text('#!/usr/bin/env bash\nprintf "%s\\n" "$@"\n')
    fake_uv.chmod(0o755)
    path = _installed(tmp_path / "chief", body=CURRENT, uv=fake_uv)

    out = subprocess.run(
        ["bash", str(path), "session", "new", "--flag", "two words", ""],
        capture_output=True,
        text=True,
        check=True,
    ).stdout

    assert out.splitlines() == [
        "run",
        "--frozen",
        "python",
        "-m",
        "chief.install",
        "session",
        "new",
        "--flag",
        "two words",
        "",
    ]


def test_help_names_the_squad_and_session_commands(tmp_path: Path) -> None:
    path = _installed(tmp_path / "chief", body=CURRENT)

    out = subprocess.run(
        ["bash", str(path), "help"], capture_output=True, text=True, check=True
    ).stdout

    assert "chief squad" in out
    assert "chief session" in out


def test_refresh_with_no_argument_uses_the_default_launcher(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = _installed(tmp_path / "chief", body=f"{MARKER}\necho old\n")
    monkeypatch.setattr("chief.install.launcher.DEFAULT_LAUNCHER", path)

    assert refresh_launcher()
    assert path.read_text() == _launcher_text(CODE, CURRENT)


def test_a_chief_command_brings_an_old_launcher_up_to_date(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = _installed(tmp_path / "chief", body=f"{MARKER}\necho old\n")
    monkeypatch.setattr("chief.install.launcher.DEFAULT_LAUNCHER", path)

    main(["squad", "list"])  # no daemon is running, so this fails; it still refreshes

    assert path.read_text() == _launcher_text(CODE, CURRENT)


async def test_accepting_a_boot_brings_an_old_launcher_up_to_date(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = _installed(tmp_path / "chief", body=f"{MARKER}\necho old\n")
    monkeypatch.setattr("chief.install.launcher.DEFAULT_LAUNCHER", path)
    monkeypatch.setattr("chief.entrypoint.mark_healthy", lambda *_: None)

    task = accept_boot(cast(Any, None), tmp_path)
    task.cancel()
    with contextlib.suppress(asyncio.CancelledError):
        await task

    assert path.read_text() == _launcher_text(CODE, CURRENT)
    assert os.access(path, os.X_OK)
