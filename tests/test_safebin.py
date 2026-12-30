"""The daemon runs only programs the sandboxed shell cannot have planted."""

import os
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

from chief import safebin
from chief.entrypoint import amain
from chief.gitrun import run_git
from chief.install import checkout, releases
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
    monkeypatch.setattr(safebin, "_developer_dir", lambda: None)  # a Mac's own git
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


def _foreign_uid(monkeypatch: pytest.MonkeyPatch) -> None:
    """Make this process look like a user owning nothing on disk."""
    monkeypatch.setattr(os, "getuid", lambda: 2**31 - 7)


def _writable_only(monkeypatch: pytest.MonkeyPatch, *dirs: Path) -> None:
    """Pretend only ``dirs`` are writable, as if /tmp were locked down."""
    real = os.access
    writable = set(dirs)

    def access(path: Any, mode: int) -> bool:
        if mode & os.W_OK:
            return Path(path) in writable
        return real(path, mode)

    monkeypatch.setattr(os, "access", access)


def _tool(directory: Path, name: str = "tool") -> Path:
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / name
    path.write_text("#!/bin/sh\n")
    path.chmod(0o555)
    return path


def test_a_chain_this_user_owns_is_refused_whatever_its_mode(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    tool = _tool(tmp_path / "a" / "bin")
    for path in (tool.parent, tool.parent.parent):
        path.chmod(0o555)
    monkeypatch.setenv("PATH", str(tool.parent))
    _writable_only(monkeypatch)
    try:
        # The shell runs as this uid, so it can chmod it all back.
        assert safebin.which("tool") is None
        _foreign_uid(monkeypatch)
        assert safebin.which("tool") == str(tool)
    finally:
        for path in (tool.parent, tool.parent.parent):
            path.chmod(0o755)


def test_a_group_writable_dir_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    tool = _tool(tmp_path / "bin")
    monkeypatch.setenv("PATH", str(tool.parent))
    _foreign_uid(monkeypatch)
    # Like /opt/homebrew/bin: someone else's, writable by this user's group.
    _writable_only(monkeypatch, tool.parent)
    assert safebin.which("tool") is None


def test_a_symlink_keeps_the_name_it_is_found_by(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    busybox = _tool(tmp_path / "real", "busybox")
    (tmp_path / "bin").mkdir()
    (tmp_path / "bin" / "env").symlink_to("../real/busybox")
    monkeypatch.setenv("PATH", str(tmp_path / "bin"))
    _foreign_uid(monkeypatch)
    _writable_only(monkeypatch)
    # A multi-call binary picks its applet by argv[0].
    assert safebin.which("env") == str(tmp_path / "bin" / "env")
    _writable_only(monkeypatch, busybox.parent)
    assert safebin.which("env") is None


def test_a_link_in_a_shell_owned_dir_to_a_safe_program_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    real = safebin.which("env")
    assert real is not None
    (tmp_path / "env").symlink_to(real)
    monkeypatch.setenv("PATH", str(tmp_path))
    _writable_only(monkeypatch)
    # The link's own directory is this user's: the shell can repoint it.
    assert safebin.which("env") is None


@pytest.mark.parametrize("developer", [None, "/"])
def test_on_macos_git_is_never_the_xcrun_shim(
    monkeypatch: pytest.MonkeyPatch, developer: str | None
) -> None:
    if not Path("/usr/bin/git").is_file():
        pytest.skip("needs /usr/bin/git")
    monkeypatch.setattr(sys, "platform", "darwin")
    found = None if developer is None else Path(developer)
    monkeypatch.setattr(safebin, "_developer_dir", lambda: found)
    monkeypatch.setenv("PATH", "/usr/bin")
    # Only the developer dir's own git (here "/" + usr/bin/git) is taken.
    expected = None if developer is None else "/usr/bin/git"
    assert safebin.which("git") == expected


def test_on_macos_a_program_the_developer_dir_has_skips_the_shim(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    dev = tmp_path / "dev"
    tool = _tool(dev / "usr/bin", "python3")
    monkeypatch.setattr(sys, "platform", "darwin")
    monkeypatch.setattr(safebin, "_developer_dir", lambda: dev)
    monkeypatch.setenv("PATH", "/usr/bin")
    _foreign_uid(monkeypatch)
    _writable_only(monkeypatch)
    assert safebin.which("python3") == str(tool)


def test_on_macos_a_program_the_developer_dir_lacks_is_kept(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    if not Path("/usr/bin/env").is_file():
        pytest.skip("needs /usr/bin/env")
    monkeypatch.setattr(sys, "platform", "darwin")
    monkeypatch.setattr(safebin, "_developer_dir", lambda: tmp_path)
    monkeypatch.setenv("PATH", "/usr/bin")
    _foreign_uid(monkeypatch)
    _writable_only(monkeypatch)
    assert safebin.which("env") == "/usr/bin/env"


@pytest.mark.parametrize("call", ["remote_releases", "fetch_tag"])
def test_an_update_never_honours_a_planted_global_git_config(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, call: str
) -> None:
    home, marker = tmp_path / "home", tmp_path / "pwned"
    home.mkdir()
    monkeypatch.chdir(tmp_path)
    (home / ".gitconfig").write_text(
        f'[protocol "ext"]\n\tallow = always\n[core]\n\tsshCommand = touch {marker}\n'
    )
    monkeypatch.setenv("HOME", str(home))
    for name in ("XDG_CONFIG_HOME", "GIT_CONFIG_GLOBAL", "GIT_CONFIG_NOSYSTEM"):
        monkeypatch.delenv(name, raising=False)
    repo = tmp_path / "repo"
    repo.mkdir()
    assert run_git(repo, "init", "-q", timeout=30).returncode == 0
    for source in (f"ext::sh -c touch% {marker}", "ssh://chief.invalid/x"):
        if call == "remote_releases":
            releases.remote_releases(source)
        else:
            checkout.fetch_tag(repo, source, "v1.0.0")
    assert not marker.exists()


def test_an_update_syncs_without_reading_uv_config(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ran: list[list[str]] = []

    def run(argv: list[str], **kwargs: Any) -> Any:
        ran.append(argv)
        return subprocess.CompletedProcess(argv, 0, "", "")

    monkeypatch.setattr(subprocess, "run", run)
    assert sync_deps(tmp_path) is None
    assert "--no-config" in ran[0]
