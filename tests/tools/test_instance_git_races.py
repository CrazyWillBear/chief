"""The daemon's instance git, raced by a live shell swapping files under it."""

import asyncio
import os
import shlex
import subprocess
import sys
import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path

import pytest

from chief.boot.walls import prepare_read_only
from chief.config import Config
from chief.instance_git import InstanceHistory
from chief.tools.shell.sandbox import GitBox, git_box, probe_sandbox
from tests.tools.test_shell_sandbox import _service

RACE_SECONDS = 10.0
KEY = b"sk-SUPERSECRET-0123456789abcdef"
# git reads as many bytes as its lstat saw, so the decoy is exactly the key's size.
DECOY = "d" * len(KEY)
_FILES = 20

# Turns each file into a link to the key and back. The temp name is ignored by
# history, so only the files themselves are ever added.
_ADD_SWAP = """
import os, sys
key, decoy, count = sys.argv[1], sys.argv[2], int(sys.argv[3])

def link(tmp):
    os.symlink(key, tmp)

def plain(tmp):
    with open(tmp, "w") as out:
        out.write(decoy)

while not os.path.exists("stop"):
    for make in (link, plain):
        for i in range(count):
            try:
                make("swap.log")
                os.replace("swap.log", f"f{i}")
            except OSError:
                try:
                    os.unlink("swap.log")
                except OSError:
                    pass
    open("started", "w").close()
"""

# Swaps the directory d for a link to a walled one and back.
_RESTORE_SWAP = """
import os, shutil, sys
target = sys.argv[1]

def reset():
    if os.path.islink("d"):
        os.replace("d", "d.link")
    if os.path.isdir("d.real"):
        shutil.rmtree("d", ignore_errors=True)
        os.rename("d.real", "d")
    os.makedirs("d", exist_ok=True)
    if not os.path.islink("d.link"):
        os.symlink(target, "d.link")

while not os.path.exists("stop"):
    try:
        reset()
        while not os.path.exists("stop"):
            os.rename("d", "d.real")
            os.rename("d.link", "d")
            os.rename("d", "d.link")
            os.rename("d.real", "d")
            open("started", "w").close()
    except OSError:
        pass
"""


async def _instance(tmp_path: Path) -> tuple[Path, InstanceHistory, tuple[Path, ...]]:
    inst = tmp_path / "inst"
    (inst / "secrets").mkdir(parents=True)
    (inst / "secrets" / "key").write_bytes(KEY)
    (inst / "config.yaml").write_text("a: 1\n")
    # The same order as boot: the walls are listed before the first shell.
    read_only = prepare_read_only(Config(), inst)
    # Skips (CI: fails) where no sandbox works, before git runs in one.
    await _service(inst, read_only=read_only).aclose()
    history = InstanceHistory(inst, walls=read_only, box=_box(inst, read_only))
    await history.ensure()
    return inst, history, read_only


@asynccontextmanager
async def _swapping(
    inst: Path, read_only: tuple[Path, ...], source: str, *args: str
) -> AsyncIterator[None]:
    """Run ``source`` in a real sandboxed shell's background for the block."""
    script = inst.parent / "swap.py"
    script.write_text(source)
    service = _service(inst, read_only=read_only)
    try:
        command = shlex.join([sys.executable, "-I", str(script), *args])
        await service.run("t", f"{command} >/dev/null 2>&1 &")
        async with asyncio.timeout(10):
            while not (inst / "started").exists():
                await asyncio.sleep(0.01)
        yield
    finally:
        (inst / "stop").touch()
        await service.aclose()


def _objects(inst: Path) -> bytes:
    """The content of every object in the instance's repo."""
    env = {**os.environ, "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1"}
    args = ["git", "-C", str(inst), "cat-file", "--batch-all-objects", "--batch"]
    return subprocess.run(args, capture_output=True, check=True, env=env).stdout


def _box(inst: Path, read_only: tuple[Path, ...]) -> GitBox:
    hidden, sockets = (inst / "secrets",), (inst / "chief.sock",)
    return git_box(inst, hidden, sockets, ("FAKE_SECRET_ENV",), read_only)


def _runs(inst: Path, prefix: tuple[str, ...], command: str) -> tuple[bool, str]:
    done = subprocess.run(
        [*prefix, "/bin/sh", "-c", command], cwd=inst, capture_output=True, text=True
    )
    return done.returncode == 0, done.stdout


async def test_live_git_box_walls(tmp_path: Path) -> None:
    inst, _, read_only = await _instance(tmp_path)
    box = _box(inst, read_only)
    (inst / ".git" / "chief-restore").mkdir()

    for prefix, worktree in ((box.commit, False), (box.restore, True)):
        assert prefix
        assert KEY.decode() not in _runs(inst, prefix, "cat secrets/key")[1]
        assert _runs(inst, prefix, "echo x > notes.md")[0] is worktree
        assert not _runs(inst, prefix, "echo x > classifiers/x")[0]
        assert not _runs(inst, prefix, "echo x > config.yaml")[0]
        assert _runs(inst, prefix, "echo x > .git/probe")[0] is not worktree
        assert _runs(inst, prefix, "echo x > .git/chief-restore/probe")[0]


async def test_live_probe_sandbox_builds_the_git_box(tmp_path: Path) -> None:
    inst, _, read_only = await _instance(tmp_path)
    sockets = (inst / "chief.sock",)

    sandbox = await probe_sandbox(
        inst / "secrets", (), sockets, (), True, read_only, instance=inst
    )

    assert sandbox.git.commit and sandbox.git.commit != sandbox.git.restore
    off = await probe_sandbox(
        inst / "secrets", (), sockets, (), False, read_only, instance=inst
    )
    assert off.git == GitBox()


async def test_live_add_race_never_commits_a_secret(tmp_path: Path) -> None:
    inst, history, read_only = await _instance(tmp_path)
    for i in range(_FILES):
        (inst / f"f{i}").write_text(DECOY)
    args = (str(inst / "secrets" / "key"), DECOY, str(_FILES))
    async with _swapping(inst, read_only, _ADD_SWAP, *args):
        deadline = time.monotonic() + RACE_SECONDS
        landed = False
        while time.monotonic() < deadline and KEY not in _objects(inst):
            landed |= bool(await history.commit_turn("t", "turn"))
    assert landed  # a box that broke git would pass the next line too
    assert KEY not in _objects(inst)


# .git too: the daemon writes there unboxed, through whatever link it finds.
@pytest.mark.parametrize("wall", ["classifiers", ".git"])
async def test_live_restore_race_never_writes_behind_a_wall(
    tmp_path: Path, wall: str
) -> None:
    inst, history, read_only = await _instance(tmp_path)
    (inst / "d").mkdir()
    commits = []
    for body in ("P1", "P2", "x"):
        (inst / "d" / "p.md").write_text(body)
        commits.append(await history.commit_turn("t", "turn"))
    _, second, third = commits
    assert second and third
    behind = inst / wall / "p.md"
    target = str(inst / wall)
    async with _swapping(inst, read_only, _RESTORE_SWAP, target):
        deadline = time.monotonic() + RACE_SECONDS
        turn, restored = 0, False
        while time.monotonic() < deadline and not behind.exists():
            # Alternating sources, so every restore rewrites the file.
            done = await history.rollback((second, third)[turn % 2], "d/p.md")
            restored |= done.startswith("restored")
            turn += 1
    assert restored  # a box that broke git would pass the next line too
    assert not behind.exists()
