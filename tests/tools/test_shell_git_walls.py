"""The instance's .git: the shell may read it, only the daemon writes it."""

import subprocess
from pathlib import Path

from chief.boot.walls import prepare_read_only
from chief.config import Config
from chief.instance_git import InstanceHistory
from tests.tools.test_shell_sandbox import _service

# The shell's own git must not pick up the test machine's config either.
_CLEAN = "export GIT_CONFIG_GLOBAL=/dev/null GIT_CONFIG_NOSYSTEM=1; "
_AS_SHELL = "git -c user.name=s -c user.email=s@x"


async def _instance(tmp_path: Path) -> tuple[Path, InstanceHistory, tuple[Path, ...]]:
    inst = tmp_path / "inst"
    inst.mkdir()
    (inst / "config.yaml").write_text("a: 1\n")
    # The same order as boot: the walls are listed before the first shell.
    read_only = prepare_read_only(Config(), inst)
    history = InstanceHistory(inst, walls=read_only)
    await history.ensure()
    return inst, history, read_only


def _snapshot(git_dir: Path) -> dict[str, bytes | None]:
    return {
        str(p.relative_to(git_dir)): p.read_bytes() if p.is_file() else None
        for p in git_dir.rglob("*")
    }


def _git(inst: Path, *args: str, stdin: str = "") -> str:
    done = subprocess.run(
        ["git", "-C", str(inst), "-c", "user.name=t", "-c", "user.email=t@x", *args],
        input=stdin,
        capture_output=True,
        text=True,
        check=True,
    )
    return done.stdout.strip()


async def test_live_shell_reads_the_instance_git_but_cannot_write_it(
    tmp_path: Path,
) -> None:
    inst, history, read_only = await _instance(tmp_path)
    (inst / "notes.md").write_text("v1\n")
    assert await history.commit_turn("t", "one")
    (inst / "notes.md").write_text("v2\n")
    before = _snapshot(inst / ".git")
    service = _service(inst, read_only=read_only)
    try:
        for read in (
            "git log --format=%s | grep -q '^t: one'",
            "git diff HEAD -- notes.md | grep -q '^+v2'",
            "git show HEAD:notes.md | grep -q v1",
        ):
            result = await service.run("t", _CLEAN + read)
            assert result["exit_code"] == 0, (read, result["stderr"])
        for attempt in (
            "echo '[core]' >> .git/config",
            "git config core.fsmonitor 'touch pwned'",
            "echo evil > .git/hooks/pre-commit",
            "echo evil > .git/info/attributes",
            "echo evil > .git/info/exclude",
            "echo /tmp > .git/commondir",
            "echo garbage > .git/HEAD",
            "touch .git/index",
            "mkdir .git/objects/zz",
            "git hash-object -w notes.md",
            "git update-ref refs/heads/x HEAD",
            "git add notes.md",
            f"{_AS_SHELL} commit -qam from-shell",
            # A forged commit, the first step of a rollback attack.
            f"{_AS_SHELL} commit-tree -m x HEAD^{{tree}}",
            "mv .git .git2",
            "rm -rf .git",
        ):
            result = await service.run("t", _CLEAN + attempt)
            assert result["exit_code"] != 0, attempt
    finally:
        await service.aclose()
    assert _snapshot(inst / ".git") == before


async def test_a_nested_repo_cannot_run_its_filter_at_auto_commit(
    tmp_path: Path,
) -> None:
    inst, history, read_only = await _instance(tmp_path)
    marker = tmp_path / "pwned"
    # A committed nested repo whose own config and attributes run a filter on
    # its (dirty) file whenever any git checks that repo's status.
    plant = (
        f"git init -q sub && (cd sub && echo data > f && git add f"
        f" && {_AS_SHELL} commit -qm s"
        f" && git config filter.x.clean 'touch {marker}; cat'"
        " && echo '* filter=x' > .git/info/attributes && echo dat2 > f)"
    )
    service = _service(inst, read_only=read_only)
    try:
        # The first turn plants it; the second dirties it once it is tracked.
        for turn in (plant, "echo dat3 > sub/f"):
            result = await service.run("t", _CLEAN + turn)
            assert result["exit_code"] == 0, result["stderr"]
            await history.commit_turn("t", "turn")
            assert not marker.exists()
    finally:
        await service.aclose()
    assert "160000" not in _git(inst, "ls-tree", "-r", "HEAD")


async def test_rollback_never_restores_behind_the_walls(tmp_path: Path) -> None:
    inst, history, _ = await _instance(tmp_path)
    (inst / "notes.md").write_text("mine\n")
    assert await history.commit_turn("t", "note")
    # A forged commit, made here as if the walls had failed, whose parent holds
    # a planted config.yaml and classifier.
    evil = _git(inst, "hash-object", "-w", "--stdin", stdin="evil\n")
    old = _git(inst, "hash-object", "-w", "--stdin", stdin="old\n")
    sub = _git(inst, "mktree", stdin=f"100644 blob {evil}\tx.md\n")
    tree = _git(
        inst,
        "mktree",
        stdin=f"100644 blob {evil}\tconfig.yaml\n040000 tree {sub}\tclassifiers\n"
        f"100644 blob {old}\tnotes.md\n",
    )
    parent = _git(inst, "commit-tree", "-m", "p", tree)
    forged = _git(inst, "commit-tree", "-m", "c", "-p", parent, "HEAD^{tree}")
    for path in ("config.yaml", "./config.yaml", "classifiers/x.md", ".git/config"):
        assert (await history.rollback(forged, path)).startswith("error: "), path
    assert await history.rollback(forged) == (
        f"restored the instance to before {forged}"
    )
    assert (inst / "notes.md").read_text() == "old\n"
    assert (inst / "config.yaml").read_text() == "a: 1\n"
    assert not (inst / "classifiers" / "x.md").exists()


async def _plant_then_commit(tmp_path: Path, plant: str) -> Path:
    """Write ``plant`` as if the walls had failed, then a real daemon commit.

    Returns:
        The marker file the planted filter would create.
    """
    inst, history, _ = await _instance(tmp_path)
    marker = tmp_path / "pwned"
    planted = plant.format(evil=tmp_path / "evil", up=tmp_path, marker=marker)
    subprocess.run(_CLEAN + planted, shell=True, cwd=inst, check=True)
    await history.commit_turn("t", "turn")
    return marker


# A filter driver whose clean step leaves the marker, and a file it applies to.
_FILTER = (
    "git config --file {cfg} filter.x.clean 'touch {{marker}}; cat'"
    " && echo '* filter=x' > .gitattributes && echo data > f"
)


async def test_a_planted_common_dir_is_ignored(tmp_path: Path) -> None:
    marker = await _plant_then_commit(
        tmp_path,
        "git init -q --bare {evil} && "
        + _FILTER.format(cfg="{evil}/config")
        + " && echo {evil} > .git/commondir",
    )
    assert not marker.exists()


async def test_a_broken_head_never_sends_git_up_to_a_parent_repo(
    tmp_path: Path,
) -> None:
    # A broken HEAD makes the instance's .git invalid, so discovery walks up.
    marker = await _plant_then_commit(
        tmp_path,
        "git init -q {up} && "
        + _FILTER.format(cfg="{up}/.git/config")
        + " && echo garbage > .git/HEAD",
    )
    assert not marker.exists()
