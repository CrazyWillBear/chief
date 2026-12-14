"""The shell sandbox: shell commands cannot read the repo's secrets/."""

import logging
from pathlib import Path

import pytest

from chief.tools.shell.frame import TIMEOUT_EXIT_CODE, resolve_shell
from chief.tools.shell.sandbox import sandbox_prefix, sandboxed_argv
from chief.tools.shell.service import ShellService


def test_macos_prefix_denies_reading_secrets_by_parameter(tmp_path: Path) -> None:
    prefix = sandbox_prefix(tmp_path, "darwin", lambda name: f"/usr/bin/{name}")
    assert prefix[0] == "/usr/bin/sandbox-exec"
    assert f"SECRETS={tmp_path.resolve()}" in prefix
    profile = prefix[prefix.index("-p") + 1]
    assert (
        '(deny file-read-data file-write* file-link (subpath (param "SECRETS")))'
        in profile
    )


def test_linux_prefix_masks_secrets_with_bwrap(tmp_path: Path) -> None:
    prefix = sandbox_prefix(tmp_path, "linux", lambda name: f"/usr/bin/{name}")
    assert prefix == (
        "/usr/bin/bwrap",
        "--dev-bind",
        "/",
        "/",
        "--tmpfs",
        str(tmp_path.resolve()),
        "--",
    )


def test_no_sandbox_tool_means_no_prefix(tmp_path: Path) -> None:
    assert sandbox_prefix(tmp_path, "linux", lambda name: None) == ()
    assert sandbox_prefix(tmp_path, "win32", lambda name: "/x") == ()


def test_unusable_sandbox_falls_back_loudly(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.WARNING)
    argv = sandboxed_argv(
        ("/bin/sh",), tmp_path / "secrets", prefix=("/nonexistent/sandbox",)
    )
    assert argv == ("/bin/sh",)
    assert "secrets/" in caplog.text


def _live_service(tmp_path: Path) -> ShellService:
    secrets = tmp_path / "secrets"
    secrets.mkdir()
    (secrets / "key").write_text("sk-SUPERSECRET")
    (tmp_path / "public.txt").write_text("hello")
    service = ShellService(
        workspace_dir=str(tmp_path),
        timeout_seconds=2.0,
        output_limit=10_000,
        secrets_dir=secrets,
    )
    if service.argv() == resolve_shell():
        pytest.skip("no working sandbox tool on this machine")
    return service


async def test_live_shell_cannot_read_secrets(tmp_path: Path) -> None:
    service = _live_service(tmp_path)
    try:
        for attempt in (
            "cat secrets/key; cat secrets/*",
            "ln secrets/key linked; cat linked",
            "mv secrets/key moved; cat moved",
            "cp secrets/key copied; cat copied",
        ):
            leaked = await service.run("t", attempt)
            assert "SUPERSECRET" not in leaked["stdout"], attempt
        assert (await service.run("t", "cat public.txt"))["stdout"] == "hello"
        slow = await service.run("t", "sleep 30", timeout=0.5)
        assert slow["exit_code"] == TIMEOUT_EXIT_CODE
    finally:
        await service.aclose()
