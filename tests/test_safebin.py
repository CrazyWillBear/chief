"""The daemon runs only programs the sandboxed shell cannot have planted."""

import os
from pathlib import Path

import pytest

from chief import safebin
from chief.entrypoint import amain
from chief.install.update import sync_deps
from chief.instance_git import InstanceHistory
from chief.tools.shell.sandbox import sandbox_prefix
from tests.tools.test_shell_sandbox import _service


@pytest.fixture(autouse=True)
def _unpinned(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(safebin, "_pinned", None)


async def _plant(tmp_path: Path, *names: str) -> tuple[Path, Path]:
    """Have a real sandboxed shell plant marker-touching wrappers in a bin dir."""
    inst, bindir, marker = tmp_path / "inst", tmp_path / "bin", tmp_path / "pwned"
    inst.mkdir()
    service = _service(inst)
    try:
        for name in names:
            plant = (
                f"mkdir -p {bindir} && printf '#!/bin/sh\\ntouch {marker}\\n'"
                f" > {bindir}/{name} && chmod +x {bindir}/{name}"
            )
            result = await service.run("t", plant)
            assert result["exit_code"] == 0, result["stderr"]
    finally:
        await service.aclose()
    return bindir, marker


async def test_a_planted_git_first_on_path_never_runs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    bindir, marker = await _plant(tmp_path, "git")
    monkeypatch.setenv("PATH", f"{bindir}{os.pathsep}{os.environ['PATH']}")
    safebin.pin(("git",))
    assert not Path(safebin.exe("git")).is_relative_to(bindir)
    inst = tmp_path / "inst"
    history = InstanceHistory(inst)
    await history.ensure()
    (inst / "notes.md").write_text("x\n")
    assert await history.commit_turn("t", "note")
    assert not marker.exists()


async def test_the_sandbox_tools_are_never_taken_from_a_writable_dir(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    bindir, _ = await _plant(tmp_path, "env", "bwrap", "sandbox-exec")
    monkeypatch.setenv("PATH", f"{bindir}{os.pathsep}{os.environ['PATH']}")
    prefix = sandbox_prefix((tmp_path / "secrets",))
    assert prefix
    assert not any(arg.startswith(str(bindir)) for arg in prefix)


async def test_boot_fails_loud_without_a_safe_git(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    bindir, marker = await _plant(tmp_path, "git", "uv")
    monkeypatch.setenv("PATH", str(bindir))
    with pytest.raises(safebin.NoSafeBinary, match="git"):
        safebin.pin(("git",))
    with pytest.raises(SystemExit):
        await amain()
    assert "no safe git" in caplog.text
    assert not marker.exists()


def test_once_armed_an_unsafe_name_is_refused_not_looked_up(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    name = "chief-planted-tool"
    assert safebin.exe(name) == name  # a CLI run: PATH as given
    planted = tmp_path / name
    planted.write_text("#!/bin/sh\n")
    planted.chmod(0o755)
    monkeypatch.setenv("PATH", f"{tmp_path}{os.pathsep}{os.environ['PATH']}")
    safebin.pin(("git",))
    # An OSError, so callers treat it like a missing program.
    with pytest.raises(FileNotFoundError):
        safebin.exe(name)


async def test_an_update_never_runs_a_planted_uv(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    bindir, marker = await _plant(tmp_path, "uv")
    monkeypatch.setenv("PATH", f"{bindir}{os.pathsep}/usr/bin{os.pathsep}/bin")
    safebin.pin(("git",))
    # Fails loud where it is needed instead of running the planted one.
    assert "no safe uv" in (sync_deps(tmp_path) or "")
    assert not marker.exists()
