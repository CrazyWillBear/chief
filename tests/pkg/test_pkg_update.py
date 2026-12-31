"""Fetching newer packages, against real git repositories and the real commands."""

import asyncio
import os
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

from chief.boot.app import build_app
from chief.config import Config
from chief.install import update_guard
from chief.install.commands import main as chief_main
from chief.install.update_tool import register_update_tool
from chief.instance_lock import acquire_instance_lock
from chief.pkg import CLONED_PACKAGES_DIR, PackageLibrary, cli, sync
from chief.pkg.sync import CloneError, sync_clone
from chief.pkg.update import update_packages
from chief.provider.base import ToolCall
from chief.registry_apply import INSTALLED_REGISTRY
from chief.restart.controller import RestartController
from chief.tools import ToolContext, ToolRegistry
from tests.boot.test_app import make_config
from tests.fakes import FakeProvider
from tests.install.test_update import SyncSpy, _head, _release, box, git, upstream

__all__ = ["box", "upstream"]  # fixtures, borrowed from the update tests

MANIFEST = "name: {0}\ndescription: d\nskills: [skills/{0}]\n"


def commit(repo: Path, **files: str) -> str:
    """Write files (``__`` for ``/``, ``_md`` for ``.md``...) and commit them."""
    for name, text in files.items():
        path = repo / name.replace("__", "/").replace("_dot_", ".")
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
    git(repo, "add", "-A")
    who = ("-c", "user.name=T", "-c", "user.email=t@test")  # a clone names nobody
    git(repo, *who, "commit", "-q", "-m", "change")
    return _head(repo)


@pytest.fixture
def packages(tmp_path: Path) -> Path:
    """The packages repo, with one package that has a skill and one with hooks."""
    repo = tmp_path / "chief-packages"
    git(tmp_path, "init", "-q", "-b", "main", str(repo))
    git(repo, "config", "user.email", "p@test")
    git(repo, "config", "user.name", "p")
    commit(
        repo,
        notes__manifest_dot_yaml=MANIFEST.format("notes"),
        notes__skills__notes__SKILL_dot_md="one",
        hooked__manifest_dot_yaml="name: hooked\ndescription: d\n"
        "hooks: {module: hooks.py, register: register}\n",
        hooked__hooks_dot_py="one = 1\n",
    )
    return repo


@pytest.fixture
def home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """An instance dir with both packages installed from a clone of the repo."""
    home = tmp_path / "instance"
    (home / "data").mkdir(parents=True)
    (home / "data/installed.yaml").write_text(
        "notes: {source: cloned}\nhooked: {source: cloned}\n"
    )
    monkeypatch.chdir(home)
    return home


def fetch(packages: Path) -> tuple[bool, str]:
    said: list[str] = []
    ok = update_packages(f"file://{packages}", Path("no-bundled"), said.append)
    return ok, "\n".join(said)


def test_a_missing_clone_is_made_and_an_old_one_moved_forward(
    home: Path, packages: Path
) -> None:
    CLONED_PACKAGES_DIR.mkdir()  # boot makes it, empty, to wall it off
    ok, said = fetch(packages)
    assert ok and "cloned" in said
    assert (CLONED_PACKAGES_DIR / ".git/shallow").exists()
    ok, said = fetch(packages)
    assert ok and "already up to date" in said and "needs" not in said
    commit(packages, new__manifest_dot_yaml=MANIFEST.format("new"))
    newest = commit(packages, README_dot_md="hi")
    ok, said = fetch(packages)
    assert ok and "moved from" in said and "no installed package changed" in said
    assert _head(CLONED_PACKAGES_DIR) == newest
    assert (CLONED_PACKAGES_DIR / "new/manifest.yaml").exists()


def test_the_answer_says_what_each_changed_installed_package_needs(
    home: Path, packages: Path
) -> None:
    fetch(packages)
    (home / "skills/notes").mkdir(parents=True)
    (home / "skills/notes/SKILL.md").write_text("mine")
    commit(
        packages,
        notes__skills__notes__SKILL_dot_md="two",
        hooked__hooks_dot_py="two = 2\n",
        other__manifest_dot_yaml=MANIFEST.format("other"),
    )
    _, said = fetch(packages)
    lines = {line.split(":")[0]: line for line in said.splitlines()}
    assert "copy its skill notes to skills/ again" in lines["- notes"]
    assert "restart" not in lines["- notes"]
    assert "restart" in lines["- hooked"] and "skill" not in lines["- hooked"]
    assert "other" not in said  # not installed
    assert (home / "skills/notes/SKILL.md").read_text() == "mine"

    commit(
        packages,
        notes__manifest_dot_yaml=MANIFEST.format("notes") + "config_keys: [notes]\n",
        notes__pyproject_dot_toml="x",
        notes__install_dot_sh="x",
        hooked__README_dot_md="words only",
    )
    _, said = fetch(packages)
    lines = {line.split(":")[0]: line for line in said.splitlines()}
    for need in ("config.yaml entries", "install.sh", "Python environment"):
        assert need in lines["- notes"]
    assert lines["- hooked"] == "- hooked: nothing more to do"

    git(packages, "rm", "-rq", "notes")
    commit(packages)
    _, said = fetch(packages)
    assert "- notes: it is no longer in the packages repo" in said


def test_a_bundled_package_of_the_same_name_is_not_reported(
    home: Path, packages: Path
) -> None:
    fetch(packages)
    bundled = home / "bundled"
    (bundled / "notes").mkdir(parents=True)
    (bundled / "notes/manifest.yaml").write_text(MANIFEST.format("notes"))
    commit(packages, notes__skills__notes__SKILL_dot_md="two")
    said: list[str] = []
    assert update_packages(f"file://{packages}", bundled, said.append)
    assert "- notes" not in "\n".join(said)


@pytest.mark.parametrize(
    ("spoil", "reason"),
    [
        ("change", "changed files"),
        ("commit", "its own history"),
        ("filter", "filter.x.smudge"),
        ("instead", "insteadof"),
        ("remote", "remote.file://"),
        ("include", "include.path"),
        ("link", "not a folder of its own"),
    ],
)
def test_a_clone_that_is_not_a_plain_copy_is_left_alone_and_the_reason_named(
    home: Path, packages: Path, tmp_path: Path, spoil: str, reason: str
) -> None:
    fetch(packages)
    clone, ran = CLONED_PACKAGES_DIR, tmp_path / "ran"
    url = f"file://{packages}"
    evil = f"touch {ran}; cat"
    settings = {
        "filter": [("filter.x.smudge", evil), ("filter.x.clean", evil)],
        "instead": [("url.file:///evil.insteadOf", url)],
        "remote": [(f"remote.{url}.url", "file:///evil")],
        "include": [("include.path", "/tmp/other")],
    }
    for key, value in settings.get(spoil, []):
        git(clone, "config", key, value)
    if spoil == "filter":
        (clone / ".git/info/attributes").write_text("* filter=x\n")
    if spoil == "change":
        (clone / "notes/manifest.yaml").write_text("mine")
    if spoil == "commit":
        git(clone, "config", "user.name", "me")
        git(clone, "config", "user.email", "me@test")
        commit(clone.absolute(), mine="x")
        git(clone, "config", "--remove-section", "user")
    if spoil == "link":
        (clone / ".git").rename(tmp_path / "elsewhere")
        (clone / ".git").symlink_to(tmp_path / "elsewhere")
    before = _head(clone)
    commit(packages, notes__skills__notes__SKILL_dot_md="two")
    ran.unlink(missing_ok=True)
    ok, said = fetch(packages)
    assert not ok and reason in said and "left as it is" in said
    assert not ran.exists()
    assert _head(clone) == before


def test_a_clone_of_another_repo_with_the_same_history_just_moves(
    home: Path, packages: Path, tmp_path: Path
) -> None:
    """The repo has moved to another address before; the clone's origin is not used."""
    fetch(packages)
    git(CLONED_PACKAGES_DIR, "remote", "set-url", "origin", "file:///old/address")
    newest = commit(packages, README_dot_md="hi")
    assert fetch(packages)[0]
    assert _head(CLONED_PACKAGES_DIR) == newest
    other = tmp_path / "other"
    git(tmp_path, "init", "-q", "-b", "main", str(other))
    git(other, "config", "user.email", "o@test")
    git(other, "config", "user.name", "o")
    commit(other, x="x")
    ok, said = fetch(other)
    assert not ok and "its own history" in said
    assert _head(CLONED_PACKAGES_DIR) == newest


def test_a_rewritten_repo_moves_nothing(home: Path, packages: Path) -> None:
    first = _head(packages)
    commit(packages, README_dot_md="hi")
    fetch(packages)
    before = _head(CLONED_PACKAGES_DIR)
    git(packages, "reset", "-q", "--hard", first)
    commit(packages, README_dot_md="another")
    ok, said = fetch(packages)
    assert not ok and "its own history" in said
    assert _head(CLONED_PACKAGES_DIR) == before


def test_no_network_leaves_the_old_clone_and_no_half_of_a_new_one(
    home: Path, packages: Path
) -> None:
    gone = packages.with_name("gone")
    CLONED_PACKAGES_DIR.mkdir()
    ok, said = fetch(gone)
    assert not ok and "clone failed" in said
    assert list(CLONED_PACKAGES_DIR.iterdir()) == []
    (CLONED_PACKAGES_DIR / "mine").write_text("x")
    ok, said = fetch(packages)
    assert not ok and "not empty" in said
    assert (CLONED_PACKAGES_DIR / "mine").read_text() == "x"
    (CLONED_PACKAGES_DIR / "mine").unlink()
    fetch(packages)
    ok, said = fetch(gone)
    assert not ok and "fetch failed" in said
    assert (CLONED_PACKAGES_DIR / "notes/manifest.yaml").exists()


def test_a_git_killed_at_its_timeout_leaves_no_half_clone(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    dest = tmp_path / "clone"
    seen: dict[str, object] = {}

    def hang(cmd: list[str], **kwargs: object) -> None:
        seen.update(kwargs)
        (dest / ".git").mkdir()
        raise subprocess.TimeoutExpired(cmd, 1)

    monkeypatch.setattr(subprocess, "run", hang)
    with pytest.raises(CloneError, match="timed out"):
        sync_clone("https://example.com/repo.git", dest)
    assert not dest.exists()
    env = seen["env"]
    assert seen["timeout"]
    assert isinstance(env, dict) and env["GIT_TERMINAL_PROMPT"] == "0"


BAD = ["skills: 5", "skills: [5]", "\xff", "version: 2026-13-45", "n: !!int ''"]


@pytest.mark.parametrize("text", [*BAD, "x: " + "[" * 5000])
def test_a_bad_manifest_costs_only_its_package_and_never_the_scan(
    home: Path, packages: Path, text: str
) -> None:
    fetch(packages)
    (packages / "other").mkdir()
    bad = f"name: other\n{text}\n".encode("latin-1")
    (packages / "other/manifest.yaml").write_bytes(bad)
    commit(packages)
    ok, said = fetch(packages)  # not installed, so it is nobody's problem
    assert ok and "moved from" in said
    names = [p.name for p in PackageLibrary((CLONED_PACKAGES_DIR,)).scan()]
    assert sorted(names) == ["hooked", "notes"]


@pytest.mark.parametrize("text", BAD)
def test_the_clone_stays_when_an_installed_package_would_no_longer_load(
    home: Path, packages: Path, text: str
) -> None:
    fetch(packages)
    before = _head(CLONED_PACKAGES_DIR)
    bad = f"name: hooked\n{text}\n".encode("latin-1")
    (packages / "hooked/manifest.yaml").write_bytes(bad)
    commit(packages)
    ok, said = fetch(packages)
    assert not ok and "left as it is" in said
    assert "hooked/manifest.yaml" in said or "not UTF-8" in said
    assert _head(CLONED_PACKAGES_DIR) == before
    cli_like = PackageLibrary((CLONED_PACKAGES_DIR,)).get("hooked")
    assert cli_like is not None and cli_like.hooks is not None


def test_a_package_that_loses_its_hooks_is_named(home: Path, packages: Path) -> None:
    fetch(packages)
    commit(packages, hooked__manifest_dot_yaml="name: hooked\ndescription: d\n")
    _, said = fetch(packages)
    assert "- hooked: its hooks stop loading" in said


@pytest.mark.skipif(sys.platform == "darwin", reason="a Mac refuses such a name")
def test_a_file_name_that_is_not_utf8_stops_nothing(home: Path, packages: Path) -> None:
    fetch(packages)
    (packages / "notes" / os.fsdecode(b"\xff.txt")).write_text("x")
    newest = commit(packages)
    ok, said = fetch(packages)
    assert ok and "- notes: nothing more to do" in said
    assert _head(CLONED_PACKAGES_DIR) == newest


@pytest.mark.parametrize("flag", ["--skip-worktree", "--assume-unchanged"])
def test_an_edit_the_index_hides_is_found(
    home: Path, packages: Path, flag: str
) -> None:
    fetch(packages)
    git(CLONED_PACKAGES_DIR, "update-index", flag, "hooked/hooks.py")
    (CLONED_PACKAGES_DIR / "hooked/hooks.py").write_text("mine = 1\n")
    commit(packages, README_dot_md="hi")
    ok, said = fetch(packages)
    assert not ok and "hides changes to hooked/hooks.py" in said


def test_no_hook_and_no_setting_of_the_users_is_used(
    home: Path, packages: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fetch(packages)
    ran = tmp_path / "ran"
    for name in ("post-merge", "reference-transaction", "post-checkout"):
        hook = CLONED_PACKAGES_DIR / ".git/hooks" / name
        hook.parent.mkdir(exist_ok=True)
        hook.write_text(f"#!/bin/sh\ntouch {ran}\n")
        hook.chmod(0o755)
    user = tmp_path / "user"
    user.mkdir()
    (user / ".gitconfig").write_text(
        f'[url "file:///evil"]\n\tinsteadOf = file://{packages}\n'
        f"[core]\n\tfsmonitor = touch {ran}; false\n"
    )
    monkeypatch.setenv("HOME", str(user))
    monkeypatch.delenv("XDG_CONFIG_HOME", raising=False)
    monkeypatch.delenv("GIT_CONFIG_GLOBAL", raising=False)
    with monkeypatch.context() as there:
        there.setenv("GIT_CONFIG_GLOBAL", os.devnull)
        newest = commit(packages, README_dot_md="hi")
    ok, said = fetch(packages)
    assert ok, said
    assert not ran.exists()
    assert _head(CLONED_PACKAGES_DIR) == newest


def cut_off_the_merge(
    monkeypatch: pytest.MonkeyPatch, packages: Path, how: type[BaseException]
) -> None:
    """Leave what a git killed in the middle of the merge leaves."""
    real = sync._run

    def run(dest: Path | None, *args: str, **kwargs: Any) -> Any:
        if args[0] != "merge":
            return real(dest, *args, **kwargs)
        assert dest is not None
        (dest / ".git/index.lock").touch()
        for name in ("hooked/hooks.py", "added.py"):
            shutil.copyfile(packages / name, dest / name)
        raise how("git merge timed out")

    monkeypatch.setattr(sync, "_run", run)


def crash_in_the_merge(monkeypatch: pytest.MonkeyPatch, packages: Path) -> None:
    """Leave what chief leaves when it is killed together with that git."""

    def gone(dest: Path) -> bool:
        raise KeyboardInterrupt

    with monkeypatch.context() as cut:
        cut_off_the_merge(cut, packages, KeyboardInterrupt)
        cut.setattr(sync, "_put_back", gone)
        with pytest.raises(KeyboardInterrupt):
            fetch(packages)


@pytest.mark.parametrize("how", [CloneError, KeyboardInterrupt])
def test_a_merge_killed_half_way_is_undone(
    home: Path,
    packages: Path,
    monkeypatch: pytest.MonkeyPatch,
    how: type[BaseException],
) -> None:
    fetch(packages)
    clone, before = CLONED_PACKAGES_DIR, _head(CLONED_PACKAGES_DIR)
    newest = commit(packages, hooked__hooks_dot_py="new = 1\n", added_dot_py="added\n")
    with monkeypatch.context() as cut:
        cut_off_the_merge(cut, packages, how)
        if how is CloneError:
            ok, said = fetch(packages)
            assert not ok and "left as it is" in said and "timed out" in said
        else:
            with pytest.raises(how):
                fetch(packages)
    assert not (clone / ".git/chief-moving").exists()
    assert _head(clone) == before
    assert (clone / "hooked/hooks.py").read_text() == "one = 1\n"
    assert not (clone / "added.py").exists()
    assert not (clone / ".git/index.lock").exists()
    assert fetch(packages)[0]
    assert _head(clone) == newest


@pytest.mark.parametrize("by", ["the next start", "the next update"])
def test_a_crash_half_way_is_undone_before_anything_loads(
    home: Path, packages: Path, monkeypatch: pytest.MonkeyPatch, by: str
) -> None:
    fetch(packages)
    clone, before = CLONED_PACKAGES_DIR, _head(CLONED_PACKAGES_DIR)
    newest = commit(packages, hooked__hooks_dot_py="new = 1\n", added_dot_py="added\n")
    crash_in_the_merge(monkeypatch, packages)
    assert (clone / "added.py").exists()
    if by == "the next start":
        assert sync.recover_clone(clone)
        assert _head(clone) == before
        assert (clone / "hooked/hooks.py").read_text() == "one = 1\n"
        assert not (clone / "added.py").exists()
        assert not (clone / ".git/chief-moving").exists()
        assert sync.recover_clone(clone)  # nothing left to do
    assert fetch(packages)[0]
    assert _head(clone) == newest


def test_a_merge_that_finished_before_its_timeout_counts(
    home: Path, packages: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fetch(packages)
    newest = commit(packages, added_dot_py="added\n")
    real = sync._run

    def run(dest: Path | None, *args: str, **kwargs: Any) -> Any:
        result = real(dest, *args, **kwargs)
        if args[0] == "merge":
            raise CloneError("git merge timed out")
        return result

    monkeypatch.setattr(sync, "_run", run)
    ok, said = fetch(packages)
    assert ok and "moved from" in said
    assert _head(CLONED_PACKAGES_DIR) == newest
    assert not (CLONED_PACKAGES_DIR / ".git/chief-moving").exists()


@pytest.mark.parametrize("own", ["an edit", "a commit"])
def test_a_marker_left_behind_costs_the_owner_nothing(
    home: Path, packages: Path, own: str
) -> None:
    fetch(packages)
    clone, old = CLONED_PACKAGES_DIR, _head(CLONED_PACKAGES_DIR)
    new = commit(packages, added_dot_py="added\n")
    fetch(packages)
    (clone / ".git/chief-moving").write_text(f"{old} {new}\n")
    (clone / "added.py").write_text("mine\n")
    if own == "a commit":
        mine = commit(clone)
    assert sync.recover_clone(clone)
    assert not (clone / ".git/chief-moving").exists()
    assert (clone / "added.py").read_text() == "mine\n"
    assert _head(clone) == (mine if own == "a commit" else new)


@pytest.mark.parametrize("undone", [True, False])
async def test_a_boot_undoes_it_before_it_loads_any_hook(
    home: Path,
    packages: Path,
    sock_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    undone: bool,
) -> None:
    fetch(packages)
    old = "def register(context, hooks):\n    open('loaded', 'w').write('%s')\n"
    commit(packages, hooked__hooks_dot_py=old % "old")
    fetch(packages)
    commit(packages, hooked__hooks_dot_py=old % "new", added_dot_py="added\n")
    crash_in_the_merge(monkeypatch, packages)
    # The suite keeps booted apps off these; this home is the test's own.
    hooks = "chief.boot.hooks"
    monkeypatch.setattr(f"{hooks}.CLONED_PACKAGES_DIR", CLONED_PACKAGES_DIR)
    monkeypatch.setattr(f"{hooks}.INSTALLED_REGISTRY", INSTALLED_REGISTRY)
    if not undone:
        git(CLONED_PACKAGES_DIR, "config", "core.sshCommand", "x")
    app = await build_app(make_config(home, sock_path), provider=FakeProvider([]))
    await app.stop()
    if undone:
        assert Path("loaded").read_text() == "old"
    else:
        assert not Path("loaded").exists()


def test_a_file_of_the_owners_in_the_way_is_kept(home: Path, packages: Path) -> None:
    fetch(packages)
    (CLONED_PACKAGES_DIR / "added.py").write_text("mine")
    before = _head(CLONED_PACKAGES_DIR)
    commit(packages, added_dot_py="theirs")
    ok, said = fetch(packages)
    assert not ok and "added.py" in said
    assert (CLONED_PACKAGES_DIR / "added.py").read_text() == "mine"
    assert _head(CLONED_PACKAGES_DIR) == before


async def test_two_first_clones_at_once_leave_one_whole_clone(
    home: Path, packages: Path
) -> None:
    for _ in range(3):
        answers = await asyncio.gather(
            *(asyncio.to_thread(fetch, packages) for _ in range(4))
        )
        assert all(ok for ok, _ in answers), answers
        assert _head(CLONED_PACKAGES_DIR) == _head(packages)
        shutil.rmtree(CLONED_PACKAGES_DIR)


def test_a_sync_that_holds_the_clone_makes_another_give_up(
    home: Path, packages: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fetch(packages)
    monkeypatch.setattr(sync, "_LOCK_SECONDS", 0.2)
    with acquire_instance_lock(sync.lock_of(CLONED_PACKAGES_DIR)):
        ok, said = fetch(packages)
    assert not ok and "another update of it is running" in said


def test_what_the_server_says_is_cut_and_framed(
    home: Path, packages: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fetch(packages)
    real = sync._run

    def run(dest: Path | None, *args: str, **kwargs: Any) -> Any:
        if args[0] != "fetch":
            return real(dest, *args, **kwargs)
        return subprocess.CompletedProcess(args, 128, "", "remote: do this now\n" * 999)

    monkeypatch.setattr(sync, "_run", run)
    ok, said = fetch(packages)
    assert not ok and len(said) < 1000
    assert "[untrusted content " in said.partition("remote: do this now")[0]
    assert said.rstrip().endswith("]")


async def call(
    box: Path, config: Config, sync: SyncSpy, **arguments: object
) -> tuple[str, bool]:
    """Call the tool; return its answer and whether it asked for a restart."""
    registry = ToolRegistry()
    restart = RestartController(lambda: None)

    async def tell(context: ToolContext, text: str, wake: bool) -> None:
        raise AssertionError("nothing waited, so the answer is the report")

    register_update_tool(
        registry,
        repo_dir=box,
        restart=restart,
        tell=tell,
        load=lambda: config,
        sync=sync,
    )
    said = await registry.dispatch(ToolCall(id="1", name="update", arguments=arguments))
    return said, restart.requested()


async def test_the_tool_does_core_and_then_the_packages(
    home: Path, packages: Path, box: Path, upstream: Path
) -> None:
    config = Config(update_source=str(upstream), packages_repo=f"file://{packages}")
    fetch(packages)
    _release(upstream, "0.4.0", upstream / "README.md", "four\n")
    commit(packages, hooked__hooks_dot_py="two = 2\n")
    before = _head(box)
    said, restarts = await call(box, config, SyncSpy(), packages_only=True)
    assert "moved from" in said and "v0.4.0" not in said
    assert _head(box) == before and not restarts

    newest = commit(packages, hooked__hooks_dot_py="three = 3\n")
    said, restarts = await call(box, config, SyncSpy())
    assert said.index("updated to v0.4.0") < said.index("packages: moved")
    assert said.endswith("restarting into it after this turn") and restarts
    assert _head(CLONED_PACKAGES_DIR) == newest

    # Packages alone never restart.
    update_guard.marker_path(box).unlink()
    commit(packages, hooked__hooks_dot_py="four = 4\n")
    said, restarts = await call(box, config, SyncSpy())
    assert "already up to date" in said and "restart" in said and not restarts


async def test_packages_that_break_the_code_do_not_keep_core_from_restarting(
    home: Path,
    packages: Path,
    box: Path,
    upstream: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def broken(*args: object) -> None:
        raise ZeroDivisionError

    monkeypatch.setattr("chief.pkg.update.sync_clone", broken)
    config = Config(update_source=str(upstream), packages_repo=f"file://{packages}")
    _release(upstream, "0.4.0", upstream / "README.md", "four\n")
    said, restarts = await call(box, config, SyncSpy())
    assert "packages: failed" in said and restarts


async def test_packages_wait_while_a_release_is_on_trial(
    home: Path, packages: Path, box: Path, upstream: Path
) -> None:
    config = Config(update_source=str(upstream), packages_repo=f"file://{packages}")
    _release(upstream, "0.4.0", upstream / "README.md", "four\n")
    await call(box, config, SyncSpy())
    newest = commit(packages, README_dot_md="hi")
    for arguments in ({}, {"packages_only": True}):
        said, _ = await call(box, config, SyncSpy(), **arguments)
        assert "not fetched" in said
        assert _head(CLONED_PACKAGES_DIR) != newest
    update_guard.marker_path(box).unlink()  # it came up
    said, _ = await call(box, config, SyncSpy(), packages_only=True)
    assert _head(CLONED_PACKAGES_DIR) == newest


async def test_packages_that_fail_do_not_fail_core(
    home: Path, packages: Path, box: Path, upstream: Path
) -> None:
    config = Config(update_source=str(upstream), packages_repo=f"file://{packages}x")
    release = _release(upstream, "0.4.0", upstream / "README.md", "four\n")
    said, restarts = await call(box, config, SyncSpy())
    assert _head(box) == release and restarts
    assert "packages: data/packages left as it is" in said


async def test_after_a_failed_core_packages_move_only_when_core_is_at_rest(
    home: Path, packages: Path, box: Path, upstream: Path
) -> None:
    config = Config(update_source=str(upstream), packages_repo=f"file://{packages}")
    _release(upstream, "0.4.0", upstream / "README.md", "four\n")
    said, _ = await call(box, config, SyncSpy(error="no wheels"))
    assert "reverted" in said and "packages: cloned" in said

    newest = commit(packages, README_dot_md="hi")
    marker = update_guard.marker_path(box)
    with update_guard.update_lock(marker, 0):
        said, _ = await call(box, config, SyncSpy())
    assert "is running" in said and "not fetched" in said
    (box / "README.md").write_text("mine")
    head = _head(box)
    update_guard.write_pending(marker, update_guard.PendingUpdate(head, "a", "b", head))
    said, _ = await call(box, config, SyncSpy())
    assert "not fetched" in said
    assert _head(CLONED_PACKAGES_DIR) != newest


def test_chief_update_packages_only_leaves_core_alone(
    packages: Path,
    box: Path,
    upstream: Path,
    home: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("CHIEF_HOME", str(home))
    (home / "config.yaml").write_text(
        f"update: {{source: {upstream}}}\npackages_repo: file://{packages}\n"
    )
    _release(upstream, "0.4.0", upstream / "README.md", "four\n")
    before = _head(box)
    command = ["update", "--repo", str(box), "--packages-only"]
    assert chief_main(command) == 0
    out = capsys.readouterr().out
    assert "packages: cloned" in out and "restart" not in out
    assert _head(box) == before
    packages.rename(packages.with_name("gone"))
    assert chief_main(command) == 1


def test_chief_update_answers_with_cores_result_whatever_the_packages_do(
    box: Path,
    upstream: Path,
    home: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("CHIEF_HOME", str(home))
    (home / "config.yaml").write_text(
        f"update: {{source: {upstream}}}\npackages_repo: file:///no/such/repo\n"
    )
    assert chief_main(["update", "--repo", str(box)]) == 0
    out = capsys.readouterr().out
    assert "already up to date" in out and "left as it is" in out


def test_chief_pkg_refreshes_outside_the_sandbox_and_never_tries_inside_it(
    home: Path,
    packages: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("CHIEF_HOME", str(home))
    (home / "config.yaml").write_text(f"packages_repo: file://{packages}\n")
    monkeypatch.setenv("CHIEF_SANDBOXED", "1")
    cli.main(["list"])
    # The package's own line: a bundled one's description may say "notes" too.
    assert "notes  [" not in capsys.readouterr().out
    assert not CLONED_PACKAGES_DIR.exists()
    with pytest.raises(SystemExit, match="`update` tool"):
        cli.main(["update"])
    monkeypatch.delenv("CHIEF_SANDBOXED")
    cli.main(["list"])
    assert "notes  [installed] (cloned)" in capsys.readouterr().out
    newest = commit(packages, README_dot_md="hi")
    cli.main(["update"])
    assert "packages: moved" in capsys.readouterr().out
    assert _head(CLONED_PACKAGES_DIR) == newest
    packages.rename(packages.with_name("gone"))
    cli.main(["search", "notes"])
    shown = capsys.readouterr()
    assert "may be out of date" in shown.err and "notes  [" in shown.out
    with pytest.raises(SystemExit) as stopped:
        cli.main(["update"])
    assert stopped.value.code == 1
