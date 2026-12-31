"""The instance history: a git repo committed per turn, restorable per file."""

import subprocess
from pathlib import Path
from typing import Any

import pytest

from chief import instance_git, instance_repo
from chief.boot.walls import prepare_read_only
from chief.config import Config
from chief.decision_records import DECISIONS_DIR
from chief.gitrun import run_git
from chief.home import code_dir
from chief.instance_git import InstanceHistory
from chief.instance_repo import IGNORED, NEVER_RESTORED
from chief.tools.shell.sandbox import GitBox


def git(root: Path, *args: str) -> str:
    done = run_git(root, *args, timeout=30)
    assert done.returncode == 0, done.stderr
    return done.stdout.strip()


def count(root: Path) -> int:
    return int(git(root, "rev-list", "--count", "HEAD"))


def write(root: Path, name: str, content: str = "x") -> None:
    path = root / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content)


@pytest.fixture
async def history(tmp_path: Path) -> InstanceHistory:
    history = InstanceHistory(tmp_path)
    await history.ensure()
    return history


async def test_ensure_creates_repo_and_one_baseline(
    tmp_path: Path, history: InstanceHistory
) -> None:
    assert "secrets/" in (tmp_path / ".git/info/exclude").read_text().splitlines()
    assert count(tmp_path) == 1
    await history.ensure()
    assert count(tmp_path) == 1


async def test_auto_modes_decision_records_are_never_committed(
    tmp_path: Path, history: InstanceHistory
) -> None:
    write(tmp_path, f"{DECISIONS_DIR}/one.json", "what was said")
    write(tmp_path, "data/hooks/auto-tool-approval/modes.json")
    await history.commit_turn("t")
    tracked = git(tmp_path, "ls-files").splitlines()
    assert "data/hooks/auto-tool-approval/modes.json" in tracked
    assert not any(name.startswith(DECISIONS_DIR) for name in tracked)


async def test_ensure_appends_to_an_existing_exclude_file(tmp_path: Path) -> None:
    git(tmp_path, "init", "-q")
    write(tmp_path, ".git/info/exclude", "mine\nsecrets/")
    await InstanceHistory(tmp_path).ensure()
    lines = (tmp_path / ".git/info/exclude").read_text().splitlines()
    assert lines[:2] == ["mine", "secrets/"]
    assert lines.count("secrets/") == 1
    assert "*.db" in lines


@pytest.mark.parametrize("gitignore", ["", "!secrets/\n!*.db\n!*.log\n"])
async def test_a_turn_editing_gitignore_cannot_expose_private_files(
    tmp_path: Path, history: InstanceHistory, gitignore: str
) -> None:
    write(tmp_path, ".gitignore", gitignore)
    for name in ("secrets/k", "data/x.db", "data/chief.log"):
        write(tmp_path, name)
    await history.commit_turn("t1")
    assert git(tmp_path, "ls-files").splitlines() == [".gitignore"]


async def test_private_and_noisy_files_are_never_tracked(tmp_path: Path) -> None:
    hidden = (
        "secrets/openrouter_api_key",
        "data/x.db",
        "data/x.db-wal",
        "data/chief.log",
        "data/audit.jsonl",
        "data/chief.lock",
        "data/chief.lock.not-a-lock-1",
        "data/state/desktop_waiting",
        "data/state/imessage_held.json",
        "data/state/imessage_held.unreadable",
        "data/state/imessage_problem",
        "data/state/inflight_turns.json",
        "data/update_status.json",  # written by a background check, at any time
        "lib/__pycache__/a.pyc",
        ".venv/pyvenv.cfg",
    )
    for name in hidden:
        write(tmp_path, name)
    history = InstanceHistory(tmp_path)
    await history.ensure()
    write(tmp_path, "notes.md")
    await history.commit_turn("t1")
    assert git(tmp_path, "ls-files").splitlines() == ["notes.md"]


CURSORS = (
    "data/imessage_cursor",
    "data/imessage_cursor.base",
    "data/imessage_cursor.owner",
    "data/imessage_cursor.owner.base",
)


async def test_the_imessage_cursor_is_never_tracked(
    tmp_path: Path, history: InstanceHistory
) -> None:
    for name in (*CURSORS, "notes.md"):
        write(tmp_path, name)
    await history.commit_turn("t1")
    assert git(tmp_path, "ls-files").splitlines() == ["notes.md"]


async def test_rollback_never_restores_a_cursor_an_older_box_tracked(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    older = tuple(p for p in IGNORED if p not in NEVER_RESTORED)
    monkeypatch.setattr(instance_repo, "IGNORED", older)
    history = InstanceHistory(tmp_path)
    await history.ensure()
    write(tmp_path, "data/imessage_cursor", "5")
    write(tmp_path, "notes.md", "v1")
    await history.commit_turn("t1")
    write(tmp_path, "notes.md", "v2")
    sha = await history.commit_turn("t1")
    assert sha
    monkeypatch.setattr(instance_repo, "IGNORED", IGNORED)
    history = InstanceHistory(tmp_path)
    await history.ensure()
    write(tmp_path, "data/imessage_cursor", "9")
    assert await history.rollback(sha) == f"restored the instance to before {sha}"
    assert (tmp_path / "notes.md").read_text() == "v1"
    assert (tmp_path / "data/imessage_cursor").read_text() == "9"


async def test_rollback_refuses_the_imessage_cursor_by_path(
    tmp_path: Path, history: InstanceHistory
) -> None:
    write(tmp_path, "notes.md")
    sha = await history.commit_turn("t1")
    assert sha
    result = await history.rollback(sha, "data/imessage_cursor")
    assert result.startswith("error:")


async def test_commit_turn_without_a_change_commits_nothing(
    tmp_path: Path, history: InstanceHistory
) -> None:
    assert await history.commit_turn("t1") is None
    assert count(tmp_path) == 1


async def test_commit_turn_names_the_thread_and_the_files(
    tmp_path: Path, history: InstanceHistory
) -> None:
    write(tmp_path, "notes.md")
    sha = await history.commit_turn("t1")
    assert sha == git(tmp_path, "rev-parse", "--short", "HEAD")
    assert git(tmp_path, "log", "-1", "--format=%s") == "t1: notes.md"
    assert await history.recent(1) == [f"{sha} t1: notes.md"]
    write(tmp_path, "b.md")
    write(tmp_path, "c.md")
    await history.commit_turn("t2")
    assert git(tmp_path, "log", "-1", "--format=%s") == "t2: b.md and 1 more"


async def test_a_nested_repo_without_commits_does_not_block_the_rest(
    tmp_path: Path, history: InstanceHistory
) -> None:
    git(tmp_path, "init", "-q", "scratch")
    write(tmp_path, "scratch/a")
    write(tmp_path, "notes.md")
    assert await history.commit_turn("t1") is not None
    assert "notes.md" in git(tmp_path, "ls-files").splitlines()


async def test_rollback_one_file(tmp_path: Path, history: InstanceHistory) -> None:
    write(tmp_path, "notes.md", "v1")
    await history.commit_turn("t1")
    write(tmp_path, "notes.md", "v2")
    write(tmp_path, "other.md", "o")
    sha = await history.commit_turn("t1")
    assert sha
    result = await history.rollback(sha, "notes.md")
    assert result == f"restored notes.md to before {sha}"
    assert (tmp_path / "notes.md").read_text() == "v1"
    assert (tmp_path / "other.md").exists()
    assert count(tmp_path) == 4
    assert await history.rollback(sha, "notes.md") == "nothing to restore"
    # A file that did not exist before that turn is deleted.
    await history.rollback(sha, "other.md")
    assert not (tmp_path / "other.md").exists()
    assert count(tmp_path) == 5


async def test_rollback_the_whole_instance_leaves_ignored_files(
    tmp_path: Path, history: InstanceHistory
) -> None:
    write(tmp_path, "notes.md", "v1")
    await history.commit_turn("t1")
    write(tmp_path, "notes.md", "v2")
    write(tmp_path, "new.md")
    sha = await history.commit_turn("t1")
    assert sha
    write(tmp_path, "secrets/k", "key")
    assert await history.rollback(sha) == f"restored the instance to before {sha}"
    assert (tmp_path / "notes.md").read_text() == "v1"
    assert not (tmp_path / "new.md").exists()
    assert (tmp_path / "secrets/k").read_text() == "key"
    assert git(tmp_path, "status", "--porcelain") == ""


async def test_rollback_first_commits_outstanding_edits(
    tmp_path: Path, history: InstanceHistory
) -> None:
    write(tmp_path, "notes.md", "v1")
    await history.commit_turn("t1")
    write(tmp_path, "notes.md", "v2")
    sha = await history.commit_turn("t1")
    assert sha
    write(tmp_path, "notes.md", "unsaved")
    write(tmp_path, "new.md", "unsaved too")
    await history.rollback(sha)
    assert (tmp_path / "notes.md").read_text() == "v1"
    saved = git(tmp_path, "rev-parse", "HEAD~1")
    assert git(tmp_path, "show", f"{saved}:notes.md") == "unsaved"
    assert git(tmp_path, "show", f"{saved}:new.md") == "unsaved too"


async def test_rollback_restores_nothing_it_could_not_save(
    tmp_path: Path, history: InstanceHistory
) -> None:
    write(tmp_path, "notes.md", "v1")
    sha = await history.commit_turn("t1")
    assert sha
    write(tmp_path, "notes.md", "unsaved")
    # Hooks never run here, so a held index lock is what makes the commit fail.
    write(tmp_path, ".git/chief-index.lock", "")
    assert (await history.rollback(sha)).startswith("error: ")
    assert (tmp_path / "notes.md").read_text() == "unsaved"


@pytest.mark.parametrize("how", ["exits 1", "times out"])
@pytest.mark.parametrize("step", ["restore", "reset"])
async def test_a_rollback_git_cannot_finish_says_so_and_loses_no_edit(
    tmp_path: Path,
    history: InstanceHistory,
    monkeypatch: pytest.MonkeyPatch,
    step: str,
    how: str,
) -> None:
    write(tmp_path, "notes.md", "v1")
    await history.commit_turn("t1")
    write(tmp_path, "notes.md", "v2")
    sha = await history.commit_turn("t1")
    assert sha
    write(tmp_path, "notes.md", "unsaved")

    def failing(root: Path, *args: str, **kwargs: Any) -> Any:
        if args[0] != step:
            return run_git(root, *args, **kwargs)
        if how == "times out":
            raise subprocess.TimeoutExpired(args, 1)
        return subprocess.CompletedProcess(args, 1, "", "no space left on device")

    monkeypatch.setattr("chief.instance_git.run_git", failing)
    assert (await history.rollback(sha)).startswith("error: ")
    monkeypatch.undo()
    # The edit was committed before anything was restored over it.
    assert git(tmp_path, "show", "HEAD:notes.md") == "unsaved"
    assert not (await history.rollback(sha)).startswith("error: ")
    assert (tmp_path / "notes.md").read_text() == "v1"


async def test_rollback_refuses_bad_input(history: InstanceHistory) -> None:
    head = (await history.recent(1))[0].split()[0]
    for commit, path in (
        ("deadbeef", None),
        ("--help", None),
        (head, "/etc/passwd"),
        (head, "../x"),
        (head, None),  # the baseline has nothing before it
    ):
        assert (await history.rollback(commit, path)).startswith("error: ")


@pytest.mark.parametrize("root", [code_dir(), code_dir() / "src"])
async def test_never_touches_the_code_checkout(
    root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def forbidden(*args: object, **kwargs: object) -> None:
        raise AssertionError("git ran in the code checkout")

    monkeypatch.setattr("chief.instance_git.run_git", forbidden)
    history = InstanceHistory(root)
    await history.ensure()
    assert await history.commit_turn("t1") is None
    assert await history.recent() == []
    assert (await history.rollback("HEAD")).startswith("error: ")


async def test_a_planted_global_git_config_never_runs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home, hooks, marker = tmp_path / "home", tmp_path / "hooks", tmp_path / "ran"
    for directory in (home, hooks):
        directory.mkdir()
    script = hooks / "pre-commit"
    script.write_text(f"#!/bin/sh\necho hook >> {marker}\n")
    fsmonitor = hooks / "fsmonitor"
    fsmonitor.write_text(f"#!/bin/sh\necho fsmonitor >> {marker}\n")
    for tool in (script, fsmonitor):
        tool.chmod(0o755)
    (home / ".gitconfig").write_text(
        f"[core]\n\thooksPath = {hooks}\n\tfsmonitor = {fsmonitor}\n"
    )
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.delenv("XDG_CONFIG_HOME", raising=False)
    repo = tmp_path / "control"
    repo.mkdir()
    git(repo, "init", "--quiet")
    write(repo, "a")
    git(repo, "add", "a")
    git(repo, "-c", "user.name=a", "-c", "user.email=a@b", "commit", "-qm", "x")
    assert marker.exists(), "the control run must trigger the planted config"
    marker.unlink()

    inst = tmp_path / "inst"
    history = InstanceHistory(inst)
    inst.mkdir()
    await history.ensure()
    write(inst, "note", "changed")
    assert await history.commit_turn("t") is not None
    assert await history.recent(5)
    assert not marker.exists()


@pytest.mark.parametrize("plant", ["config", "gitfile"])
async def test_boot_turns_history_off_and_tells_the_owner(
    tmp_path: Path, plant: str
) -> None:
    if plant == "config":
        git(tmp_path, "init", "-q")
        git(tmp_path, "config", "filter.x.clean", "cat")
    else:
        write(tmp_path, ".git", "gitdir: /elsewhere\n")
    history = InstanceHistory(tmp_path)
    await history.ensure()
    write(tmp_path, "notes.md")
    assert await history.commit_turn("t1") is None
    assert (await history.rollback("HEAD")).startswith("error: ")
    told: list[str] = []

    async def send(text: str) -> None:
        told.append(text)

    await history.notify(send)
    assert len(told) == 1
    assert ("filter.x.clean" if plant == "config" else ".git is a file") in told[0]


async def test_a_healthy_history_tells_the_owner_nothing(
    history: InstanceHistory,
) -> None:
    async def send(text: str) -> None:
        raise AssertionError(text)

    await history.notify(send)


async def test_the_daemon_never_reads_the_shells_index(
    tmp_path: Path, history: InstanceHistory
) -> None:
    write(tmp_path, ".git/index", "garbage")
    write(tmp_path, "notes.md")
    assert await history.commit_turn("t1")
    # The shell's git status still sees the daemon's view.
    assert git(tmp_path, "status", "--porcelain") == ""


async def test_the_index_copy_never_follows_a_link(
    tmp_path: Path,
) -> None:
    inst, victim = tmp_path / "inst", tmp_path / "victim"
    inst.mkdir()
    victim.write_text("key")
    history = InstanceHistory(inst)
    await history.ensure()
    (inst / ".git" / "chief-index.copy").symlink_to(victim)
    write(inst, "notes.md")

    assert await history.commit_turn("t1")

    assert victim.read_text() == "key"
    assert not (inst / ".git" / "index").is_symlink()
    assert git(inst, "status", "--porcelain") == ""


async def test_a_killed_restores_leftovers_do_not_turn_history_off(
    tmp_path: Path, history: InstanceHistory
) -> None:
    write(tmp_path, ".git/chief-restore/index.lock")
    (tmp_path / ".git/chief-restore/planted").symlink_to(tmp_path / "nowhere")
    later = InstanceHistory(tmp_path)

    await later.ensure()

    assert later.problem is None
    assert not (tmp_path / ".git/chief-restore").exists()


@pytest.mark.parametrize(
    "link", [".git", ".git/config", "dangling", ".git/info/exclude", "hardlink"]
)
async def test_a_symlinked_git_or_git_entry_turns_history_off(
    tmp_path: Path, link: str
) -> None:
    inst, elsewhere = tmp_path / "inst", tmp_path / "elsewhere"
    inst.mkdir()
    if link == ".git":
        elsewhere.mkdir()
        git(elsewhere, "init", "-q")
        (inst / ".git").symlink_to(elsewhere / ".git")
    elif link == ".git/config":
        git(inst, "init", "-q")
        elsewhere.mkdir()
        (elsewhere / "config").write_text("[core]\n")
        (inst / ".git" / "config").unlink()
        (inst / ".git" / "config").symlink_to(elsewhere / "config")
    elif link == ".git/info/exclude":
        git(inst, "init", "-q")
        (inst / ".git" / "info" / "exclude").unlink(missing_ok=True)
        (inst / ".git" / "info" / "exclude").symlink_to(tmp_path / "nowhere")
    elif link == "hardlink":
        git(inst, "init", "-q")
        # A second name the shell can write, for the file the daemon trusts.
        (tmp_path / "config").hardlink_to(inst / ".git" / "config")
    else:
        (inst / ".git").symlink_to(tmp_path / "nowhere")
        # Boot walls .git before the history: a dangling link must not crash it.
        prepare_read_only(Config(), inst)
        assert not (tmp_path / "nowhere").exists()
    history = InstanceHistory(inst)
    await history.ensure()
    expected = "hard-linked" if link == "hardlink" else "symlink"
    assert history.problem is not None and expected in history.problem
    write(inst, "notes.md")
    assert await history.commit_turn("t1") is None
    assert not (tmp_path / "nowhere").exists()


async def test_leftover_git_locks_are_cleared_at_boot(tmp_path: Path) -> None:
    await InstanceHistory(tmp_path).ensure()
    # What a git killed at its timeout leaves behind.
    for lock in ("chief-index.lock", "HEAD.lock", "refs/heads/master.lock"):
        write(tmp_path, f".git/{lock}")
    history = InstanceHistory(tmp_path)
    await history.ensure()
    write(tmp_path, "notes.md")
    assert await history.commit_turn("t1")
    assert not list((tmp_path / ".git").rglob("*.lock"))


async def test_a_timed_out_git_leaves_no_lock_behind(
    tmp_path: Path, history: InstanceHistory, monkeypatch: pytest.MonkeyPatch
) -> None:
    def killed(*args: Any, **kwargs: Any) -> Any:
        # The lock a git killed mid-write leaves, then its timeout.
        write(tmp_path, ".git/chief-index.lock")
        raise subprocess.TimeoutExpired("git", 30)

    monkeypatch.setattr(instance_git, "run_git", killed)
    write(tmp_path, "notes.md")
    assert await history.commit_turn("t1") is None
    assert not (tmp_path / ".git" / "chief-index.lock").exists()
    monkeypatch.setattr(instance_git, "run_git", run_git)
    assert await history.commit_turn("t1")


async def test_rollback_refuses_a_symlinked_wall_by_the_path_git_sees(
    tmp_path: Path,
) -> None:
    inst, outside = tmp_path / "inst", tmp_path / "outside"
    inst.mkdir()
    outside.mkdir()
    (inst / "linked").symlink_to(outside)
    history = InstanceHistory(inst, walls=(inst / "linked",))
    await history.ensure()
    for path in ("linked", "LINKED/x.md"):
        assert await history.rollback("HEAD", path) == (
            f"error: {path} is read-only to the agent"
        )


async def test_pack_runs_one_foreground_gc_and_boot_runs_none(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[tuple[tuple[str, ...], float]] = []

    def record(repo_dir: Path, *args: str, **kwargs: Any) -> Any:
        calls.append((args, kwargs["timeout"]))
        return run_git(repo_dir, *args, **kwargs)

    monkeypatch.setattr(instance_git, "run_git", record)
    history = InstanceHistory(tmp_path)
    await history.ensure()
    # ensure() is inside the update health window; a slow gc there rolls back.
    assert not [call for call in calls if "gc" in call[0]]
    await history.pack()
    packed = [call for call in calls if "gc" in call[0]]
    assert packed == [calls[-1]]
    args, timeout = packed[0]
    assert args[-3:] == ("gc", "--auto", "--quiet")
    assert "gc.autoDetach=false" in args
    assert f"gc.auto={instance_repo.GC_AUTO}" in args
    assert timeout == instance_repo.GC_TIMEOUT


async def test_a_failed_gc_leaves_history_on(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def timing_out(repo_dir: Path, *args: str, **kwargs: Any) -> Any:
        if "gc" in args:
            raise subprocess.TimeoutExpired("git", 1)
        return run_git(repo_dir, *args, **kwargs)

    monkeypatch.setattr(instance_git, "run_git", timing_out)
    history = InstanceHistory(tmp_path)
    await history.ensure()
    await history.pack()
    assert history.problem is None
    write(tmp_path, "notes.md")
    assert await history.commit_turn("t")


async def test_only_the_restore_runs_in_the_restore_box(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    log = tmp_path / "git.log"
    monkeypatch.setenv("LOG", str(log))
    script = 'echo "$0 $*" | head -1 >> "$LOG"; exec "$@"'
    box = GitBox(
        commit=("/bin/sh", "-c", script, "commit"),
        restore=("/bin/sh", "-c", script, "restore"),
    )
    inst = tmp_path / "inst"
    inst.mkdir()
    history = InstanceHistory(inst, box=box)
    await history.ensure()
    write(inst, "notes.md", "v1")
    sha = await history.commit_turn("t")
    assert sha

    assert (await history.rollback(sha)).startswith("restored")

    ran = log.read_text().splitlines()
    restores = [line for line in ran if " restore " in line]
    others = [line for line in ran if " restore " not in line]
    assert restores and all(line.startswith("restore ") for line in restores)
    assert others and all(line.startswith("commit ") for line in others)


async def test_the_browser_profile_is_never_in_history(
    tmp_path: Path, history: InstanceHistory
) -> None:
    write(tmp_path, "data/playwright/profile/Cache/blob", "big")
    write(tmp_path, "notes.md")
    await history.commit_turn("t1")
    assert git(tmp_path, "ls-files", "data/playwright") == ""
    # An older instance that already tracked it drops it on the next turn.
    git(tmp_path, "add", "-f", "data/playwright/profile/Cache/blob")
    write(tmp_path, "notes.md", "v2")
    await history.commit_turn("t1")
    assert git(tmp_path, "ls-files", "data/playwright") == ""


def test_untracking_many_files_stays_under_the_argument_limit() -> None:
    # The mini tracked 47,864 profile files; one rm over all of them is E2BIG.
    paths = [f"data/playwright/profile/f{i}" for i in range(5000)]
    removed: list[str] = []

    def fake(*args: str, **_: Any) -> "subprocess.CompletedProcess[str]":
        out = ""
        if "--ignored" in args:
            out = "\0".join(paths) + "\0"
        if "rm" in args:
            batch = list(args[args.index("--") + 1 :])
            assert len(batch) <= instance_repo.RM_BATCH
            removed.extend(batch)
        return subprocess.CompletedProcess(args, 0, out, "")

    instance_repo.unstage_unsafe(fake)
    assert removed == paths


async def test_squad_worktrees_stay_out_of_history(
    tmp_path: Path, history: InstanceHistory
) -> None:
    write(tmp_path, "worktrees/site/a/f.txt")
    write(tmp_path, "skills/worktrees/SKILL.md")  # only the top folder is left out
    assert await history.commit_turn("t")
    assert git(tmp_path, "ls-files").splitlines() == ["skills/worktrees/SKILL.md"]


async def test_a_tracked_file_its_sandbox_hides_is_dropped(tmp_path: Path) -> None:
    write(tmp_path, "elsewhere/state/held.json")
    await InstanceHistory(tmp_path).ensure()
    assert git(tmp_path, "ls-files") == "elsewhere/state/held.json"
    later = InstanceHistory(tmp_path, hidden=(tmp_path / "elsewhere/state",))
    await later.ensure()
    assert git(tmp_path, "ls-files") == ""
