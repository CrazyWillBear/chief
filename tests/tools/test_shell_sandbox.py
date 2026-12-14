"""The shell sandbox: shell commands cannot read secrets/ or blocked paths."""

import logging
from pathlib import Path

import pytest

from chief.tools.shell.frame import TIMEOUT_EXIT_CODE, resolve_shell
from chief.tools.shell.sandbox import (
    SANDBOXED_ENV,
    SandboxNotice,
    build_sandbox,
    sandbox_prefix,
)
from chief.tools.shell.service import ShellService


def _which(name: str) -> str:
    return f"/usr/bin/{name}"


def test_macos_prefix_denies_every_hidden_path(tmp_path: Path) -> None:
    a, b = tmp_path / "secrets", tmp_path / "ssh"
    prefix = sandbox_prefix((a, b), "darwin", _which)
    assert prefix[:3] == ("/usr/bin/env", f"{SANDBOXED_ENV}=1", "/usr/bin/sandbox-exec")
    assert f"P0={a.resolve()}" in prefix and f"P1={b.resolve()}" in prefix
    profile = prefix[prefix.index("-p") + 1]
    assert (
        "(deny file-read-data file-write* file-link "
        '(subpath (param "P0")) (subpath (param "P1")))'
    ) in profile


def test_linux_prefix_masks_dirs_with_tmpfs_and_files_with_null(
    tmp_path: Path,
) -> None:
    folder = tmp_path / "secrets"
    folder.mkdir()
    single = tmp_path / "token"
    single.write_text("t")
    prefix = sandbox_prefix((folder, single), "linux", _which)
    assert prefix == (
        "/usr/bin/env",
        f"{SANDBOXED_ENV}=1",
        "/usr/bin/bwrap",
        "--dev-bind",
        "/",
        "/",
        "--tmpfs",
        str(folder.resolve()),
        "--ro-bind",
        "/dev/null",
        str(single.resolve()),
        "--",
    )


def test_no_sandbox_tool_means_no_prefix(tmp_path: Path) -> None:
    assert sandbox_prefix((tmp_path,), "linux", lambda name: None) == ()
    assert sandbox_prefix((tmp_path,), "win32", _which) == ()


def test_build_sandbox_creates_secrets_and_skips_missing_blocked_paths(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.INFO)
    seen: list[tuple[Path, ...]] = []

    def prefix(hidden: tuple[Path, ...]) -> tuple[str, ...]:
        seen.append(hidden)
        return ()

    build_sandbox(
        ("/bin/sh",),
        tmp_path / "secrets",
        ("~/definitely-not-here-xyz",),
        enabled=True,
        prefix=prefix,
    )
    assert (tmp_path / "secrets").is_dir()
    assert seen == [(tmp_path / "secrets",)]
    assert "definitely-not-here-xyz" in caplog.text


def test_unusable_sandbox_falls_back_with_a_problem(tmp_path: Path) -> None:
    sandbox = build_sandbox(
        ("/bin/sh",),
        tmp_path / "secrets",
        (),
        enabled=True,
        prefix=lambda hidden: ("/nonexistent/sandbox",),
    )
    assert sandbox.argv == ("/bin/sh",)
    assert sandbox.problem is not None


def test_disabled_sandbox_is_a_problem_too(tmp_path: Path) -> None:
    sandbox = build_sandbox(("/bin/sh",), tmp_path / "secrets", (), enabled=False)
    assert sandbox.argv == ("/bin/sh",)
    assert sandbox.problem is not None and "shell.sandbox" in sandbox.problem


async def test_notice_only_on_change(tmp_path: Path) -> None:
    sent: list[str] = []

    async def send(text: str) -> None:
        sent.append(text)

    state = tmp_path / "shell-sandbox-state"
    await SandboxNotice(state, send).check(None)  # first boot, healthy: quiet
    await SandboxNotice(state, send).check("no bwrap")
    await SandboxNotice(state, send).check("no bwrap")  # unchanged: quiet
    await SandboxNotice(state, send).check(None)  # back on: news
    assert len(sent) == 2
    assert "NOT sandboxed" in sent[0] and "no bwrap" in sent[0]
    assert "back on" in sent[1]


async def test_notice_that_fails_to_send_stays_due(tmp_path: Path) -> None:
    async def broken(text: str) -> None:
        raise OSError("channel down")

    sent: list[str] = []

    async def send(text: str) -> None:
        sent.append(text)

    state = tmp_path / "shell-sandbox-state"
    await SandboxNotice(state, broken).check("no bwrap")
    await SandboxNotice(state, send).check("no bwrap")
    assert len(sent) == 1


def _live_service(tmp_path: Path) -> ShellService:
    secrets = tmp_path / "secrets"
    secrets.mkdir()
    (secrets / "key").write_text("sk-SUPERSECRET")
    blocked = tmp_path / "blocked"
    blocked.mkdir()
    (blocked / "id").write_text("ssh-SUPERSECRET")
    (tmp_path / "public.txt").write_text("hello")
    sandbox = build_sandbox(resolve_shell(), secrets, (str(blocked),), enabled=True)
    if sandbox.problem is not None:
        pytest.skip(f"no working sandbox here: {sandbox.problem}")
    return ShellService(
        workspace_dir=str(tmp_path),
        timeout_seconds=2.0,
        output_limit=10_000,
        argv=sandbox.argv,
    )


async def test_live_shell_cannot_read_hidden_paths(tmp_path: Path) -> None:
    service = _live_service(tmp_path)
    try:
        for attempt in (
            "cat secrets/key; cat secrets/*; cat blocked/id",
            "ln secrets/key linked; cat linked",
            "mv secrets/key moved; cat moved",
            "cp secrets/key copied; cat copied",
        ):
            leaked = await service.run("t", attempt)
            assert "SUPERSECRET" not in leaked["stdout"], attempt
        assert (await service.run("t", "cat public.txt"))["stdout"] == "hello"
        env = await service.run("t", f"echo ${SANDBOXED_ENV}")
        assert env["stdout"].strip() == "1"
        slow = await service.run("t", "sleep 30", timeout=0.5)
        assert slow["exit_code"] == TIMEOUT_EXIT_CODE
    finally:
        await service.aclose()
