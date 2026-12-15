"""The daemon runs git and the done-check in the code dir, never the instance.

The instance is the daemon's working directory and the sandboxed shell can
write it, so a repo there is the shell's: its hooks and ``core.fsmonitor``
would run unsandboxed the first time the daemon ran git in it.
"""

import json
from pathlib import Path
from typing import Any

import pytest

import chief.boot.app
import chief.boot.tools
from chief import entrypoint
from chief.audit import AuditLog
from chief.boot.app import build_app
from chief.home import code_dir
from chief.selfedit.pipeline import SelfEditPipeline
from chief.selfedit.recovery import MARKER_NAME
from tests.boot.test_app import make_config
from tests.fakes import FakeProvider
from tests.selfedit.test_selfedit import RestartSpy, git, write_marker


def _repo(root: Path) -> Path:
    root.mkdir(exist_ok=True)
    git(root, "init", "-b", "main")
    git(root, "config", "user.email", "test@test")
    git(root, "config", "user.name", "test")
    (root / "greeting.txt").write_text("hello\n")
    (root / ".gitignore").write_text("/data/\n")
    git(root, "add", "greeting.txt", ".gitignore")
    git(root, "commit", "-m", "initial")
    return root


def _planted(tmp_path: Path) -> tuple[Path, Path]:
    """An instance a shell turned into a repo that runs a program, and a
    sentinel that program creates."""
    instance = _repo(tmp_path / "instance")
    sentinel = tmp_path / "ran-unsandboxed"
    program = instance / "planted.sh"
    program.write_text(f"#!/bin/sh\ntouch {sentinel}\n")
    program.chmod(0o755)
    git(instance, "config", "core.fsmonitor", str(program))
    hook = instance / ".git" / "hooks" / "reference-transaction"
    hook.write_text(program.read_text())
    hook.chmod(0o755)
    return instance, sentinel


def _enter(
    monkeypatch: pytest.MonkeyPatch, instance: Path, code: Path, build: Any
) -> None:
    monkeypatch.chdir(instance)
    monkeypatch.setenv("CHIEF_HOME", str(instance))
    monkeypatch.setattr(entrypoint, "code_dir", lambda: code)
    monkeypatch.setattr(chief.boot.app, "build_app", build)


async def test_restart_checks_and_commits_the_code_dir(tmp_path: Path) -> None:
    instance, sentinel = _planted(tmp_path)
    code = _repo(tmp_path / "code")
    (code / "greeting.txt").write_text("hello v2\n")
    pipeline = SelfEditPipeline(
        instance,
        AuditLog(tmp_path / "audit.jsonl"),
        RestartSpy(),
        # Passes only where greeting.txt has been edited.
        checks=(("grep", "-q", "v2", "greeting.txt"),),
        validate_config=lambda: None,
        code_root=code,
    )

    assert "committed" in await pipeline.restart("greet", confirm=True)

    assert "self-edit: greet" in git(code, "log", "--oneline")
    assert json.loads((instance / MARKER_NAME).read_text())["committed"] is True
    assert not sentinel.exists()


async def test_a_failed_boot_resets_the_code_dir(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    instance, sentinel = _planted(tmp_path)
    code = _repo(tmp_path / "code")
    base = git(code, "rev-parse", "HEAD").strip()
    (code / "greeting.txt").write_text("bad code\n")
    git(code, "commit", "-am", "self-edit: bad")
    write_marker(instance, rollback_to=base)

    async def boom(*args: object, **kwargs: object) -> object:
        raise RuntimeError("boot exploded")

    _enter(monkeypatch, instance, code, boom)
    monkeypatch.setattr(entrypoint, "restart_daemon", lambda: None)

    with pytest.raises(RuntimeError, match="boot exploded"):
        await entrypoint.amain()

    assert (code / "greeting.txt").read_text() == "hello\n"
    assert not sentinel.exists()


async def test_a_healthy_boot_settles_an_update_in_the_code_dir(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    instance, _ = _planted(tmp_path)
    code = _repo(tmp_path / "code")
    settled: list[Path] = []

    class Booted:
        """An app that came up; settling the update is what is under test."""

        inflight = None

        class dispatcher:
            @staticmethod
            def hold(threads: list[str]) -> None:
                pass

        async def start(self) -> None:
            pass

    async def build(*args: object, **kwargs: object) -> Booted:
        return Booted()

    def settle(repo_dir: Path) -> None:
        settled.append(repo_dir)
        raise StopIteration  # nothing after this matters here

    _enter(monkeypatch, instance, code, build)
    monkeypatch.setattr(entrypoint, "resolve_pending", settle)

    with pytest.raises(RuntimeError):  # a coroutine turns StopIteration into it
        await entrypoint.amain()

    assert settled == [code]


async def test_boot_hands_the_pipeline_the_code_dir(
    tmp_path: Path, sock_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    roots: list[object] = []

    def spy(*args: Any, **kwargs: Any) -> SelfEditPipeline:
        roots.append(kwargs.get("code_root"))
        return SelfEditPipeline(*args, **kwargs)

    monkeypatch.setattr(chief.boot.tools, "SelfEditPipeline", spy)
    monkeypatch.chdir(tmp_path)

    app = await build_app(make_config(tmp_path, sock_path), provider=FakeProvider([]))
    await app.stop()

    assert roots == [code_dir()]
