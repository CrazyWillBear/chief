"""The release + update system, end-to-end against real git repositories.

Git is never faked here. This feature *is* git behaviour, so a mocked runner
would assert nothing — the pattern the old ``install/update.py`` tests used and
the reason they missed everything. Only the dependency sync is stood in for.
"""

import shutil
import subprocess
from collections.abc import Callable
from dataclasses import replace
from pathlib import Path

import pytest

from chief import safebin
from chief.gitrun import run_git
from chief.home import chief_home
from chief.install import checkout, releases, update_guard, updatecheck
from chief.install.commands import main
from chief.install.release import cut_release
from chief.install.update import update


def git(repo: Path, *args: str) -> str:
    result = subprocess.run(
        ["git", "-C", str(repo), *args], capture_output=True, text=True
    )
    assert result.returncode == 0, f"git {' '.join(args)}: {result.stderr}"
    return result.stdout


def _commit(repo: Path, message: str) -> str:
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", message)
    return git(repo, "rev-parse", "HEAD").strip()


def _write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)


@pytest.fixture
def upstream(tmp_path: Path) -> Path:
    """A real upstream repo at v0.3.0, shaped like core's tree."""
    repo = tmp_path / "upstream"
    repo.mkdir()
    git(repo, "init", "-q", "-b", "main")
    git(repo, "config", "user.email", "release@test")
    git(repo, "config", "user.name", "release")
    _write(repo / "pyproject.toml", '[project]\nname = "chief"\nversion = "0.3.0"\n')
    _write(repo / "src/chief/boot/app.py", "line1\nline2\nline3\n")
    _write(repo / "README.md", "chief\n")
    # Instance data is already outside the lineage — but skills/ is not yet,
    # which is the pre-migration state every existing box is in.
    _write(repo / ".gitignore", "/data/\n/config.yaml\n/secrets/*\n")
    _commit(repo, "v0.3.0")
    git(repo, "tag", "v0.3.0")
    return repo


@pytest.fixture
def box(tmp_path: Path, upstream: Path) -> Path:
    """A real install: cloned from upstream at v0.3.0."""
    repo = tmp_path / "box"
    git(tmp_path, "clone", "-q", str(upstream), str(repo))
    git(repo, "config", "user.email", "box@test")
    git(repo, "config", "user.name", "box")
    return repo


class SyncSpy:
    """Stands in for ``uv sync``; records the checkouts it was asked to sync."""

    def __init__(self, error: str | None = None) -> None:
        self.calls: list[Path] = []
        self.error = error

    def __call__(self, repo_dir: Path) -> str | None:
        self.calls.append(repo_dir)
        return self.error


def _release(upstream: Path, version: str, edit: Path, text: str) -> str:
    """Cut a new upstream release touching one file."""
    _write(edit, text)
    _write(
        upstream / "pyproject.toml",
        f'[project]\nname = "chief"\nversion = "{version}"\n',
    )
    commit = _commit(upstream, f"release {version}")
    git(upstream, "tag", f"v{version}")
    return commit


def _local_commit(box: Path, path: Path, text: str) -> str:
    _write(path, text)
    return _commit(box, "a local commit")


# --- versions and release resolution ----------------------------------------


def test_parse_version_accepts_only_release_tags() -> None:
    assert releases.parse_version("v1.2.3") == releases.Version(1, 2, 3)
    assert releases.parse_version("1.2.3") is None
    assert releases.parse_version("v1.2") is None
    assert releases.parse_version("v1.2.3-rc1") is None


def test_versions_order_numerically_not_lexically() -> None:
    assert releases.Version(0, 9, 0) < releases.Version(0, 10, 0)
    assert releases.Version(0, 3, 0) < releases.Version(1, 0, 0)


def test_bump_resets_the_lesser_parts() -> None:
    version = releases.Version(0, 3, 4)
    assert str(version.bump("patch")) == "v0.3.5"
    assert str(version.bump("minor")) == "v0.4.0"
    assert str(version.bump("major")) == "v1.0.0"


def test_newest_release_reads_real_tags(upstream: Path) -> None:
    _release(upstream, "0.10.0", upstream / "README.md", "ten\n")
    _release(upstream, "0.4.0", upstream / "README.md", "four\n")
    newest = releases.newest_release(upstream)
    assert newest is not None
    assert newest.tag == "v0.10.0"  # numeric, not lexical
    assert newest.commit == git(upstream, "rev-parse", "v0.10.0^{commit}").strip()


def test_newest_release_is_none_without_tags(tmp_path: Path) -> None:
    repo = tmp_path / "bare"
    repo.mkdir()
    git(repo, "init", "-q")
    assert releases.newest_release(repo) is None


def test_project_version_round_trips(upstream: Path) -> None:
    pyproject = upstream / "pyproject.toml"
    assert releases.read_project_version(pyproject) == releases.Version(0, 3, 0)
    releases.write_project_version(pyproject, releases.Version(1, 2, 3))
    assert releases.read_project_version(pyproject) == releases.Version(1, 2, 3)
    assert 'name = "chief"' in pyproject.read_text()


# --- updating: switching to a release tag -----------------------------------


def _head(repo: Path) -> str:
    return git(repo, "rev-parse", "HEAD").strip()


def _update(
    box: Path,
    upstream: Path,
    sync: Callable[[Path], str | None],
    say: list[str] | None = None,
) -> int:
    said = [] if say is None else say
    return update(
        repo_dir=box,
        source=str(upstream),
        say=said.append,
        sync=sync,
    )


def test_update_fast_forwards_a_clean_box_and_syncs(box: Path, upstream: Path) -> None:
    release = _release(upstream, "0.4.0", upstream / "README.md", "chief v0.4.0\n")
    said: list[str] = []
    sync = SyncSpy()
    assert _update(box, upstream, sync, said) == 0
    assert _head(box) == release
    assert (box / "README.md").read_text() == "chief v0.4.0\n"
    assert sync.calls == [box]
    assert any("updated to v0.4.0" in line for line in said)


def test_update_is_a_no_op_when_head_contains_the_newest_release(
    box: Path, upstream: Path
) -> None:
    ahead = _local_commit(box, box / "src/chief/local.py", "x\n")
    said: list[str] = []
    sync = SyncSpy()
    assert _update(box, upstream, sync, said) == 0
    assert _head(box) == ahead
    assert sync.calls == []
    assert any("up to date" in line for line in said)


def test_update_refuses_local_commits_and_moves_nothing(
    box: Path, upstream: Path
) -> None:
    mine = _local_commit(box, box / "src/chief/local.py", "x\n")
    _release(upstream, "0.4.0", upstream / "README.md", "four\n")
    said: list[str] = []
    sync = SyncSpy()
    assert _update(box, upstream, sync, said) == 1
    assert _head(box) == mine
    assert (box / "README.md").read_text() == "chief\n"
    assert sync.calls == []
    assert any("local commits" in line for line in said)
    assert not update_guard.marker_path(box).exists()


def test_update_refuses_a_dirty_tracked_tree(box: Path, upstream: Path) -> None:
    before = _head(box)
    _release(upstream, "0.4.0", upstream / "README.md", "four\n")
    (box / "src/chief/boot/app.py").write_text("half-finished edit\n")
    said: list[str] = []
    assert _update(box, upstream, SyncSpy(), said) == 1
    assert _head(box) == before
    assert (box / "src/chief/boot/app.py").read_text() == "half-finished edit\n"
    assert any("uncommitted" in line for line in said)


def test_a_failed_sync_reverts_to_the_previous_commit(
    box: Path, upstream: Path
) -> None:
    before = _head(box)
    _release(upstream, "0.4.0", upstream / "README.md", "four\n")
    said: list[str] = []
    sync = SyncSpy(error="no network")
    assert _update(box, upstream, sync, said) == 1
    assert _head(box) == before
    assert sync.calls == [box, box]
    assert not update_guard.marker_path(box).exists()
    assert any("reverted to v0.3.0" in line and "no network" in line for line in said)


def test_the_release_is_on_trial_before_its_code_is_there(
    box: Path, upstream: Path
) -> None:
    """Killed halfway, the next boot must be able to go back."""
    before = _head(box)
    release = _release(upstream, "0.4.0", upstream / "README.md", "four\n")
    marker = update_guard.marker_path(box)

    class Killed(Exception):
        """Stands in for the end of the process."""

    def sync(repo: Path) -> str | None:
        assert update_guard.switching(box)
        raise Killed

    with pytest.raises(Killed):
        _update(box, upstream, sync)
    assert _head(box) == release
    pending = update_guard.read_pending(marker)
    assert pending is not None
    assert (pending.previous, pending.target_commit) == (before, release)
    assert not update_guard.switching(box)  # a dead one holds nothing up
    assert _update(box, upstream, SyncSpy()) == 0
    assert not update_guard.switching(box)


def test_an_update_waits_until_the_one_before_has_proven_itself(
    box: Path, upstream: Path
) -> None:
    """It booted once; a second marker would take away its way back, or bring back
    its own once it is healthy."""
    _release(upstream, "0.4.0", upstream / "README.md", "four\n")
    assert _update(box, upstream, SyncSpy()) == 0
    marker = update_guard.marker_path(box)
    on_trial = update_guard.read_pending(marker)
    assert on_trial is not None
    on_trial = replace(on_trial, boots=1)
    update_guard.write_pending(marker, on_trial)
    _release(upstream, "0.5.0", upstream / "README.md", "five\n")
    said: list[str] = []
    assert _update(box, upstream, SyncSpy(), said) == 1
    assert _head(box) == on_trial.target_commit
    assert update_guard.read_pending(marker) == on_trial
    assert any("v0.4.0 is still being tried out" in line for line in said)


def test_a_marker_from_before_the_checkout_was_moved_holds_nothing_up(
    box: Path, upstream: Path
) -> None:
    _release(upstream, "0.4.0", upstream / "README.md", "four\n")
    old = _head(box)
    assert _update(box, upstream, SyncSpy()) == 0
    marker = update_guard.marker_path(box)
    on_trial = update_guard.read_pending(marker)
    assert on_trial is not None
    update_guard.write_pending(marker, replace(on_trial, boots=1))
    git(box, "reset", "-q", "--hard", old)
    release = _release(upstream, "0.5.0", upstream / "README.md", "five\n")
    assert _update(box, upstream, SyncSpy()) == 0
    pending = update_guard.read_pending(marker)
    assert pending is not None
    assert (pending.previous, pending.target_commit) == (old, release)


def test_an_update_that_can_not_move_keeps_the_marker_of_the_one_before(
    box: Path, upstream: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _release(upstream, "0.4.0", upstream / "README.md", "four\n")
    assert _update(box, upstream, SyncSpy()) == 0
    before = update_guard.read_pending(update_guard.marker_path(box))
    _release(upstream, "0.5.0", upstream / "README.md", "five\n")
    monkeypatch.setattr(checkout, "fast_forward", lambda repo, commit: "no")
    assert _update(box, upstream, SyncSpy()) == 1
    assert update_guard.read_pending(update_guard.marker_path(box)) == before


def test_an_update_killed_early_leaves_the_way_back_to_what_last_ran(
    box: Path, upstream: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Never to v0.4.0, which was installed but not started once."""
    proven = _head(box)
    _release(upstream, "0.4.0", upstream / "README.md", "four\n")
    assert _update(box, upstream, SyncSpy()) == 0
    _release(upstream, "0.5.0", upstream / "README.md", "five\n")

    def killed(repo: Path, commit: str) -> str | None:
        raise KeyboardInterrupt

    with monkeypatch.context() as patch, pytest.raises(KeyboardInterrupt):
        patch.setattr(checkout, "fast_forward", killed)
        _update(box, upstream, SyncSpy())
    assert _update(box, upstream, SyncSpy()) == 0
    pending = update_guard.read_pending(update_guard.marker_path(box))
    assert pending is not None
    assert (pending.previous, pending.previous_label) == (proven, "v0.3.0")


def test_update_with_no_safe_uv_moves_nothing(
    box: Path, upstream: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def raise_no_uv(name: str) -> str:
        raise safebin.NoSafeBinary("no safe uv on PATH")

    before = _head(box)
    _release(upstream, "0.4.0", upstream / "README.md", "four\n")
    monkeypatch.setattr("chief.install.update.exe", raise_no_uv)
    said: list[str] = []
    assert _update(box, upstream, sync := SyncSpy(), said) == 1
    assert _head(box) == before
    assert sync.calls == []
    assert not update_guard.marker_path(box).exists()
    assert any("no safe uv" in line and "chief update" in line for line in said)


def test_update_leaves_untracked_instance_data_alone(box: Path, upstream: Path) -> None:
    """Installed skills, config, secrets and data are not in any release tree."""
    _write(box / "skills/self-edit/SKILL.md", "chief's own edit\n")
    _write(box / "config.yaml", "models: {}\n")
    _release(upstream, "0.4.0", upstream / "README.md", "four\n")
    assert _update(box, upstream, SyncSpy()) == 0
    assert (box / "skills/self-edit/SKILL.md").read_text() == "chief's own edit\n"
    assert (box / "config.yaml").read_text() == "models: {}\n"


def test_an_uncommitted_lock_rewrite_never_blocks_an_update(
    box: Path, upstream: Path
) -> None:
    """`uv run` rewriting uv.lock is not an edit the owner made (#157)."""
    _write(upstream / "uv.lock", 'name = "chief"\nversion = "0.3.0"\n')
    _commit(upstream, "lock")
    git(box, "pull", "-q", "origin", "main")
    release = _release(upstream, "0.4.0", upstream / "README.md", "new\n")
    (box / "uv.lock").write_text('name = "chief"\nversion = "0.3.0"\n# churn\n')
    assert _update(box, upstream, SyncSpy()) == 0
    assert _head(box) == release
    assert "churn" not in (box / "uv.lock").read_text()


def test_update_lands_on_the_tag_not_a_newer_untagged_branch_commit(
    box: Path, upstream: Path
) -> None:
    release = _release(upstream, "0.4.0", upstream / "README.md", "four\n")
    _local_commit(upstream, upstream / "README.md", "untagged\n")
    assert _update(box, upstream, SyncSpy()) == 0
    assert _head(box) == release


def test_update_ignores_tags_that_did_not_come_from_the_source(
    box: Path, upstream: Path, tmp_path: Path
) -> None:
    release = _release(upstream, "0.4.0", upstream / "README.md", "four\n")
    elsewhere = tmp_path / "elsewhere"
    git(tmp_path, "clone", "-q", str(upstream), str(elsewhere))
    git(elsewhere, "config", "user.email", "other@test")
    git(elsewhere, "config", "user.name", "other")
    _release(elsewhere, "0.5.0", elsewhere / "README.md", "five\n")
    git(box, "fetch", "-q", str(elsewhere), "+refs/tags/*:refs/tags/*")
    assert _update(box, upstream, SyncSpy()) == 0
    assert _head(box) == release


def test_update_refuses_a_tag_that_moved_between_listing_and_fetching(
    box: Path, upstream: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    before = _head(box)
    _release(upstream, "0.4.0", upstream / "README.md", "four\n")
    listed = [releases.Release(releases.Version(0, 4, 0), "0" * 40)]
    monkeypatch.setattr(releases, "remote_releases", lambda source: listed)
    said: list[str] = []
    assert _update(box, upstream, SyncSpy(), said) == 1
    assert _head(box) == before
    assert any("tag moved" in line for line in said)


def test_update_reports_an_unreachable_source(box: Path, tmp_path: Path) -> None:
    said: list[str] = []
    assert _update(box, tmp_path / "nowhere", SyncSpy(), said) == 1
    assert any("could not list releases" in line for line in said)


def test_update_records_the_previous_tag_for_revert(box: Path, upstream: Path) -> None:
    before = _head(box)
    release = _release(upstream, "0.4.0", upstream / "README.md", "four\n")
    switched: list[str] = []
    assert (
        update(
            repo_dir=box,
            source=str(upstream),
            say=lambda _: None,
            sync=SyncSpy(),
            on_switched=switched.append,
        )
        == 0
    )
    assert switched == ["v0.4.0"]
    marker = update_guard.marker_path(box)
    assert update_guard.read_pending(marker) == update_guard.PendingUpdate(
        previous=before,
        previous_label="v0.3.0",
        target="v0.4.0",
        target_commit=release,
    )


def test_a_second_update_before_boot_keeps_the_original_previous(
    box: Path, upstream: Path
) -> None:
    before = _head(box)
    _release(upstream, "0.4.0", upstream / "README.md", "four\n")
    assert _update(box, upstream, SyncSpy()) == 0
    _release(upstream, "0.5.0", upstream / "README.md", "five\n")
    assert _update(box, upstream, SyncSpy()) == 0
    pending = update_guard.read_pending(update_guard.marker_path(box))
    assert pending is not None
    assert (pending.previous, pending.target) == (before, "v0.5.0")


# --- cutting a release ------------------------------------------------------


def _push_target(tmp_path: Path, upstream: Path) -> Path:
    """Give the upstream repo a real remote to push into."""
    remote = tmp_path / "remote.git"
    git(tmp_path, "init", "-q", "--bare", str(remote))
    git(upstream, "remote", "add", "origin", str(remote))
    git(upstream, "push", "-q", "-u", "origin", "main")
    return remote


def test_release_bumps_tags_and_pushes(tmp_path: Path, upstream: Path) -> None:
    remote = _push_target(tmp_path, upstream)
    published: list[str] = []
    said: list[str] = []
    assert (
        cut_release(
            repo_dir=upstream,
            part="minor",
            checks=(("true",),),
            publish=lambda tag, notes: published.append(tag),
            say=said.append,
        )
        == 0
    )
    assert releases.read_project_version(upstream / "pyproject.toml") == (
        releases.Version(0, 4, 0)
    )
    assert git(upstream, "rev-parse", "v0.4.0^{commit}").strip()
    assert "v0.4.0" in git(remote, "tag", "--list")
    assert published == ["v0.4.0"]
    assert not git(upstream, "status", "--porcelain").strip()


@pytest.mark.parametrize("gh", ["works", "fails", "missing"])
def test_release_creates_the_github_release_from_any_directory(
    tmp_path: Path, upstream: Path, monkeypatch: pytest.MonkeyPatch, gh: str
) -> None:
    """`chief` runs in the instance directory, where gh finds no repository."""
    remote = _push_target(tmp_path, upstream)
    programs, elsewhere = tmp_path / "bin", tmp_path / "elsewhere"
    programs.mkdir()
    elsewhere.mkdir()
    for name in ("git", "true"):
        (programs / name).symlink_to(shutil.which(name) or name)
    if gh != "missing":
        code = 0 if gh == "works" else 1
        body = f'pwd -P > {tmp_path}/ran\nprintf "%s\\n" "$@" >> {tmp_path}/ran\n'
        (programs / "gh").write_text(
            f"#!/bin/sh\n{body}echo no such repo >&2\nexit {code}\n"
        )
        (programs / "gh").chmod(0o755)
    monkeypatch.setenv("PATH", str(programs))
    monkeypatch.chdir(elsewhere)
    said: list[str] = []
    assert (
        cut_release(
            repo_dir=upstream, part="minor", checks=(("true",),), say=said.append
        )
        == 0
    )
    assert "v0.4.0" in git(remote, "tag", "--list")
    if gh != "missing":
        where, *words = (tmp_path / "ran").read_text().splitlines()
        assert where == str(upstream.resolve())
        assert words[:3] == ["release", "create", "v0.4.0"]
        assert "--verify-tag" in words
    warnings = [line for line in said if line.startswith("warning")]
    assert len(warnings) == (gh != "works")
    if warnings:
        # A command that works as printed, from wherever it is pasted.
        assert (
            f"cd {upstream} && gh release create v0.4.0 --verify-tag "
            "--title v0.4.0 --generate-notes"
        ) in warnings[0]


def test_release_bumps_the_lockfile_copy_of_the_version_too(
    tmp_path: Path, upstream: Path
) -> None:
    """A stale lock version makes every `uv run` rewrite uv.lock (#157)."""
    lock = 'version = 1\n\n[[package]]\nname = "chief"\nversion = "0.3.0"\n'
    _write(
        upstream / "uv.lock", lock + '\n[[package]]\nname = "x"\nversion = "0.3.0"\n'
    )
    _commit(upstream, "add a lock")
    _push_target(tmp_path, upstream)
    cut_release(
        repo_dir=upstream,
        part="patch",
        checks=(("true",),),
        publish=lambda tag, notes: None,
        say=lambda _: None,
    )
    text = (upstream / "uv.lock").read_text()
    assert 'name = "chief"\nversion = "0.3.1"' in text
    assert 'name = "x"\nversion = "0.3.0"' in text
    assert not git(upstream, "status", "--porcelain").strip()


def test_release_refuses_a_detached_head(tmp_path: Path, upstream: Path) -> None:
    _push_target(tmp_path, upstream)
    git(upstream, "checkout", "-q", "--detach")
    said: list[str] = []
    assert (
        cut_release(
            repo_dir=upstream,
            part="patch",
            checks=(("true",),),
            publish=lambda tag, notes: None,
            say=said.append,
        )
        == 1
    )
    assert not git(upstream, "tag", "--list", "v0.3.1").strip()
    assert any("branch" in line for line in said)


def test_release_refuses_a_dirty_tree(tmp_path: Path, upstream: Path) -> None:
    _push_target(tmp_path, upstream)
    (upstream / "README.md").write_text("uncommitted\n")
    said: list[str] = []
    assert (
        cut_release(
            repo_dir=upstream,
            part="patch",
            checks=(("true",),),
            publish=lambda tag, notes: None,
            say=said.append,
        )
        == 1
    )
    assert not git(upstream, "tag", "--list", "v0.3.1").strip()
    assert any("uncommitted" in line for line in said)


def test_release_refuses_a_red_done_check(tmp_path: Path, upstream: Path) -> None:
    _push_target(tmp_path, upstream)
    said: list[str] = []
    assert (
        cut_release(
            repo_dir=upstream,
            part="patch",
            checks=(("false",),),
            publish=lambda tag, notes: None,
            say=said.append,
        )
        == 1
    )
    assert not git(upstream, "tag", "--list", "v0.3.1").strip()
    assert releases.read_project_version(upstream / "pyproject.toml") == (
        releases.Version(0, 3, 0)
    )
    assert any("done-check" in line for line in said)


def test_release_notes_list_the_commits_since_the_last_tag(
    tmp_path: Path, upstream: Path
) -> None:
    _push_target(tmp_path, upstream)
    _write(upstream / "src/chief/new.py", "feature\n")
    _commit(upstream, "feat: a new thing")
    notes: list[str] = []
    cut_release(
        repo_dir=upstream,
        part="patch",
        checks=(("true",),),
        publish=lambda tag, body: notes.append(body),
        say=lambda _: None,
    )
    assert "feat: a new thing" in notes[0]


# --- the cached "is there a newer release?" verdict -------------------------


def test_check_reports_the_running_tag_and_the_newest_one(
    box: Path, upstream: Path
) -> None:
    _release(upstream, "0.4.0", upstream / "README.md", "four\n")
    status = updatecheck.refresh(
        box, source=str(upstream), status_path=box / "data/update_status.json"
    )
    assert status is not None
    assert (status.current, status.latest) == ("v0.3.0", "v0.4.0")
    assert status.behind


def test_check_writes_under_the_repo_whatever_the_cwd(
    box: Path, upstream: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    monkeypatch.chdir(elsewhere)
    assert updatecheck.refresh(box, source=str(upstream)) is not None
    assert (box / "data/update_status.json").is_file()
    assert not (elsewhere / "data").exists()


def test_check_is_not_behind_at_the_newest_release(box: Path, upstream: Path) -> None:
    status = updatecheck.refresh(
        box, source=str(upstream), status_path=box / "data/update_status.json"
    )
    assert status is not None
    assert (status.current, status.latest) == ("v0.3.0", "v0.3.0")
    assert not status.behind


def test_check_reports_no_running_tag_on_an_untagged_commit(
    box: Path, upstream: Path
) -> None:
    _release(upstream, "0.4.0", upstream / "README.md", "four\n")
    _local_commit(box, box / "src/chief/local.py", "x\n")
    status = updatecheck.refresh(
        box, source=str(upstream), status_path=box / "data/update_status.json"
    )
    assert status is not None and status.current == ""
    assert status.behind
    assert "on an untagged commit" in (updatecheck.notice(status) or "")


def test_check_updates_command_reports_without_changing_anything(
    box: Path, upstream: Path, capsys: "pytest.CaptureFixture[str]"
) -> None:
    _release(upstream, "0.4.0", upstream / "README.md", "four\n")
    before = git(box, "rev-parse", "HEAD").strip()
    _configure_source(upstream)
    assert main(["check-updates", "--repo", str(box)]) == 0
    assert "v0.4.0" in capsys.readouterr().out
    assert git(box, "rev-parse", "HEAD").strip() == before
    assert not git(box, "status", "--porcelain", "--untracked-files=no").strip()


def _configure_source(upstream: Path) -> None:
    _write(chief_home() / "config.yaml", f"update:\n  source: {upstream}\n")


def test_update_command_switches_to_the_configured_sources_tag(
    box: Path,
    upstream: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: "pytest.CaptureFixture[str]",
) -> None:
    release = _release(upstream, "0.4.0", upstream / "README.md", "four\n")
    _configure_source(upstream)
    # The one stand-in: the box has no real lockfile to sync.
    assert update.__kwdefaults__ is not None
    monkeypatch.setitem(update.__kwdefaults__, "sync", lambda repo_dir: None)
    assert main(["update", "--repo", str(box)]) == 0
    assert _head(box) == release
    pending = update_guard.read_pending(update_guard.marker_path(box))
    assert pending is not None and pending.target == "v0.4.0"
    assert "chief stop && chief start" in capsys.readouterr().out


def test_run_git_runs_in_the_repo_without_prompting(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    git(tmp_path, "init", "-q")
    assert run_git(tmp_path, "rev-parse", "--git-dir", timeout=10).returncode == 0
    seen: list[object] = []

    def fake_run(cmd: list[str], **kwargs: object) -> None:
        seen.extend([cmd, kwargs["env"]])

    monkeypatch.setattr(subprocess, "run", fake_run)
    run_git(None, "clone", "url", timeout=1)
    run_git(tmp_path, "status", timeout=1, no_prompt=False)
    cmd, env, local_cmd, local_env = seen
    assert cmd == ["git", "clone", "url"]
    assert isinstance(env, dict) and env["GIT_TERMINAL_PROMPT"] == "0"
    assert local_cmd == ["git", "-C", str(tmp_path), "status"]
    assert local_env is None


# --- releases listed by the source ------------------------------------------


def test_remote_releases_lists_only_release_tags_with_their_commits(
    upstream: Path,
) -> None:
    annotated = _local_commit(upstream, upstream / "README.md", "four\n")
    git(upstream, "tag", "-a", "v0.4.0", "-m", "four")
    git(upstream, "tag", "v1.0.0-rc1")
    _local_commit(upstream, upstream / "README.md", "untagged\n")
    found = releases.remote_releases(str(upstream))
    assert found is not None
    assert [r.tag for r in found] == ["v0.3.0", "v0.4.0"]
    assert found[-1].commit == annotated


def test_remote_releases_is_none_for_an_unreachable_source(tmp_path: Path) -> None:
    assert releases.remote_releases(str(tmp_path / "nowhere")) is None
