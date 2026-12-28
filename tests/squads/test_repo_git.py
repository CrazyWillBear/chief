"""Squad git on a real repo, through the real sandbox."""

import shlex
import shutil
import socket
import subprocess
import sys
from pathlib import Path

import pytest

from chief.persistence.worktrees import Worktree
from chief.squads import repo_git
from chief.squads.repo_git import GitTimeoutError, RepoGit
from chief.squads.text import SquadError
from chief.tools.shell.sandbox import build_sandbox, sandbox_prefix
from tests.tools.test_shell_sandbox import PROBE, require_sandbox

BRANCH = "squad/site/a"


def git(folder: Path, *args: str) -> str:
    """The test's own git, as the owner or a member would run it."""
    who = ("-c", "user.name=t", "-c", "user.email=t@x")
    done = subprocess.run(
        ["git", "-C", str(folder), *who, *args],
        capture_output=True,
        text=True,
        check=True,
    )
    return done.stdout.strip()


def make_repo(folder: Path) -> Path:
    """A repo on ``main`` whose one commit holds ``f.txt``."""
    folder.mkdir(parents=True)
    git(folder, "init", "-q", "-b", "main")
    (folder / "f.txt").write_text("one\n")
    git(folder, "add", ".")
    git(folder, "commit", "-qm", "one")
    return folder


def sandboxed_git(tmp_path: Path, wall: Path | None = None) -> RepoGit:
    """Git in the real sandbox, with ``wall`` read-only."""
    read_only = (wall,) if wall else ()
    sandbox = build_sandbox(
        ("/bin/sh",),
        tmp_path / "secrets",
        (),
        enabled=True,
        prefix=lambda hidden: sandbox_prefix(hidden, read_only=read_only),
    )
    require_sandbox(sandbox)
    return RepoGit(sandbox.wrapper)


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    return make_repo(tmp_path / "repo")


@pytest.fixture
def boxed(tmp_path: Path) -> RepoGit:
    return sandboxed_git(tmp_path)


@pytest.fixture
def tree(tmp_path: Path, repo: Path, boxed: RepoGit) -> Worktree:
    """A worktree made by the code under test."""
    folder = tmp_path / "w" / "site" / "a"
    boxed.add(repo, folder, BRANCH)
    return Worktree("web:a", "1@x", "web:lead", str(repo), str(folder), BRANCH)


def commit(folder: Path, name: str = "new.txt") -> None:
    (folder / name).write_text("x\n")
    git(folder, "add", ".")
    git(folder, "commit", "-qm", name)


def test_a_repo_cannot_reach_past_the_walls(tmp_path: Path, repo: Path) -> None:
    wall, ran = tmp_path / "wall", tmp_path / "ran"
    wall.mkdir()
    (tmp_path / "probe.py").write_text(PROBE)
    with socket.create_server(("127.0.0.1", 0)) as listener:
        probe = shlex.join(
            [sys.executable, str(tmp_path / "probe.py"), str(listener.getsockname()[1])]
        )
        evil = tmp_path / "evil.sh"
        evil.write_text(
            f"#!/bin/sh\necho $1 >> {ran}\necho x > {wall}/pwned\n"
            f"{probe} >/dev/null 2>&1 && echo NETWORK >> {ran}\ncat\n"
        )
        evil.chmod(0o755)
        (repo / ".gitattributes").write_text("*.txt filter=evil\n")
        git(repo, "add", ".")
        git(repo, "commit", "-qm", "attributes")
        git(repo, "config", "filter.evil.smudge", f"{evil} smudge")
        git(repo, "config", "filter.evil.clean", f"{evil} clean")
        git(repo, "config", "core.fsmonitor", f"{evil} fsmonitor")
        hook = repo / ".git" / "hooks" / "post-checkout"
        hook.write_text(f"#!/bin/sh\n{evil} hook </dev/null\nexit 1\n")
        hook.chmod(0o755)

        boxed = sandboxed_git(tmp_path, wall)
        folder = tmp_path / "w" / "a"
        boxed.add(repo, folder, BRANCH)
        (folder / "f.txt").touch()  # makes git compare it through the clean filter
        made = Worktree("web:a", "1@x", "web:lead", str(repo), str(folder), BRANCH)
        assert boxed.keep_reason(made) is None
        boxed.remove(made)
    assert not folder.exists()
    # Both filters ran, the hook and fsmonitor did not, and none got out.
    assert set(ran.read_text().split()) == {"smudge", "clean"}
    assert list(wall.iterdir()) == []


def test_without_a_sandbox_git_never_runs(tmp_path: Path, repo: Path) -> None:
    with pytest.raises(SquadError, match="sandbox"):
        RepoGit(()).add(repo, tmp_path / "w", BRANCH)
    assert not (tmp_path / "w").exists()


def test_an_untouched_worktree_goes_with_its_branch(
    repo: Path, boxed: RepoGit, tree: Worktree
) -> None:
    assert boxed.has_branch(repo, BRANCH)
    assert boxed.keep_reason(tree) is None
    boxed.remove(tree)
    assert not Path(tree.path).exists()
    assert not boxed.has_branch(repo, BRANCH)
    assert git(repo, "worktree", "list").count("\n") == 0


def test_merged_commits_are_safe_to_remove(
    repo: Path, boxed: RepoGit, tree: Worktree
) -> None:
    commit(Path(tree.path))
    assert "no other branch" in (boxed.keep_reason(tree) or "")
    git(repo, "merge", "-q", BRANCH)
    assert boxed.keep_reason(tree) is None


def test_commits_left_on_the_squads_branch_are_kept(
    repo: Path, boxed: RepoGit, tree: Worktree
) -> None:
    # HEAD moved back to main's commit, but the branch still holds new work.
    commit(Path(tree.path))
    git(Path(tree.path), "checkout", "-q", "--detach", "main")
    assert "no other branch" in (boxed.keep_reason(tree) or "")


def test_detached_commits_are_kept(boxed: RepoGit, tree: Worktree) -> None:
    git(Path(tree.path), "checkout", "-q", "--detach")
    commit(Path(tree.path))
    assert "no other branch" in (boxed.keep_reason(tree) or "")


@pytest.mark.parametrize("change", ["edit", "new file", "staged"])
def test_uncommitted_work_is_kept_even_if_the_repo_hides_new_files(
    repo: Path, boxed: RepoGit, tree: Worktree, change: str
) -> None:
    git(repo, "config", "status.showUntrackedFiles", "no")
    folder = Path(tree.path)
    (folder / ("f.txt" if change == "edit" else "n.txt")).write_text("mine\n")
    if change == "staged":
        git(folder, "add", "n.txt")
    assert "uncommitted" in (boxed.keep_reason(tree) or "")
    with pytest.raises(SquadError):  # git's own check, should one appear later
        boxed.remove(tree)
    assert folder.exists()


def test_a_missing_folder_is_a_reason_to_keep_the_branch(
    boxed: RepoGit, tree: Worktree
) -> None:
    Path(tree.path).rename(Path(tree.path).with_name("moved"))
    assert boxed.keep_reason(tree) is not None


def test_a_branch_checked_out_elsewhere_is_left(
    tmp_path: Path, repo: Path, boxed: RepoGit, tree: Worktree
) -> None:
    git(Path(tree.path), "checkout", "-q", "--detach")
    git(repo, "checkout", "-q", BRANCH)
    boxed.remove(tree)
    assert not Path(tree.path).exists()
    assert boxed.has_branch(repo, BRANCH)


def test_a_failed_checkout_leaves_nothing_behind(
    tmp_path: Path, repo: Path, boxed: RepoGit
) -> None:
    (repo / ".gitattributes").write_text("*.txt filter=broken\n")
    git(repo, "add", ".")
    git(repo, "commit", "-qm", "attributes")
    git(repo, "config", "filter.broken.smudge", "false")
    git(repo, "config", "filter.broken.required", "true")
    with pytest.raises(SquadError):
        boxed.add(repo, tmp_path / "w" / "a", BRANCH)
    assert not (tmp_path / "w" / "a").exists()
    assert not boxed.has_branch(repo, BRANCH)


def test_a_checkout_that_hangs_leaves_nothing_behind(
    tmp_path: Path, repo: Path, boxed: RepoGit, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(repo_git, "_TIMEOUT_SECONDS", 3.0)
    (repo / ".gitattributes").write_text("*.txt filter=slow\n")
    git(repo, "add", ".")
    git(repo, "commit", "-qm", "attributes")
    git(repo, "config", "filter.slow.smudge", "sleep 1000")
    with pytest.raises(GitTimeoutError):
        boxed.add(repo, tmp_path / "w" / "a", BRANCH)
    assert not (tmp_path / "w" / "a").exists()
    assert not boxed.has_branch(repo, BRANCH)
    assert git(repo, "worktree", "list").count("\n") == 0


def test_a_remake_makes_a_missing_folder_again(
    repo: Path, boxed: RepoGit, tree: Worktree
) -> None:
    folder = Path(tree.path)
    commit(folder)
    tip = git(repo, "rev-parse", BRANCH)
    shutil.rmtree(folder)
    boxed.remake(tree)
    assert (folder / "new.txt").exists()
    assert git(folder, "branch", "--show-current") == BRANCH
    assert git(repo, "rev-parse", BRANCH) == tip


def test_a_remake_leaves_a_folder_that_came_back(
    repo: Path, boxed: RepoGit, tree: Worktree
) -> None:
    folder = Path(tree.path)
    commit(folder)
    shutil.rmtree(folder)
    git(repo, "worktree", "add", "-qf", str(folder), BRANCH)  # its session was faster
    (folder / "draft.txt").write_text("mine\n")
    before = git(repo, "worktree", "list"), git(repo, "rev-parse", BRANCH)
    boxed.remake(tree)
    assert (folder / "draft.txt").read_text() == "mine\n"
    assert (git(repo, "worktree", "list"), git(repo, "rev-parse", BRANCH)) == before


def test_a_remake_keeps_detached_commits_that_are_on_no_branch(
    repo: Path, boxed: RepoGit, tree: Worktree
) -> None:
    folder = Path(tree.path)
    git(folder, "checkout", "-q", "--detach")
    commit(folder)
    tip = git(folder, "rev-parse", "HEAD")
    shutil.rmtree(folder)
    before = git(repo, "worktree", "list")
    with pytest.raises(SquadError) as refused:
        boxed.remake(tree)
    assert str(refused.value) == (
        f"{folder} had commits on no branch, up to {tip}; "
        "put a branch on that commit first"
    )
    assert git(repo, "worktree", "list") == before and tip[:7] in before
    assert not folder.exists() and boxed.has_branch(repo, BRANCH)
    git(repo, "branch", "saved", tip)  # what the error asks for
    boxed.remake(tree)
    assert git(folder, "branch", "--show-current") == BRANCH


@pytest.mark.parametrize("on_its_branch", [False, True])
def test_a_remake_goes_on_when_a_detached_head_holds_nothing_new(
    repo: Path, boxed: RepoGit, tree: Worktree, on_its_branch: bool
) -> None:
    folder = Path(tree.path)
    if on_its_branch:  # and on no other
        commit(folder)
    git(folder, "checkout", "-q", "--detach")
    shutil.rmtree(folder)
    boxed.remake(tree)
    assert git(folder, "branch", "--show-current") == BRANCH
    assert (folder / "new.txt").exists() == on_its_branch


def test_a_remake_that_hangs_leaves_only_the_branch(
    repo: Path, boxed: RepoGit, tree: Worktree, monkeypatch: pytest.MonkeyPatch
) -> None:
    folder = Path(tree.path)
    commit(folder)
    shutil.rmtree(folder)
    monkeypatch.setattr(repo_git, "_TIMEOUT_SECONDS", 3.0)
    (repo / ".git" / "info" / "attributes").write_text("*.txt filter=slow\n")
    git(repo, "config", "filter.slow.smudge", "sleep 1000")
    with pytest.raises(GitTimeoutError):
        boxed.remake(tree)
    assert not folder.exists()
    assert "new.txt" in git(repo, "ls-tree", "--name-only", BRANCH)


def test_a_filter_that_floods_is_cut_off(
    tmp_path: Path, repo: Path, boxed: RepoGit, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(repo_git, "_TIMEOUT_SECONDS", 10.0)
    (repo / ".gitattributes").write_text("*.txt filter=loud\n")
    git(repo, "add", ".")
    git(repo, "commit", "-qm", "attributes")
    loud = "head -c 20000000 /dev/zero >&2; sleep 1000"
    git(repo, "config", "filter.loud.smudge", loud)
    with pytest.raises(SquadError, match="printed over"):
        boxed.add(repo, tmp_path / "w" / "a", BRANCH)
    assert not (tmp_path / "w" / "a").exists()
    assert not boxed.has_branch(repo, BRANCH)


def test_a_failed_add_leaves_a_folder_it_did_not_make(
    tmp_path: Path, repo: Path, boxed: RepoGit
) -> None:
    taken = tmp_path / "taken"
    make_repo(taken)
    with pytest.raises(SquadError):
        boxed.add(repo, taken, BRANCH)
    assert (taken / "f.txt").exists()
    assert not boxed.has_branch(repo, BRANCH)
