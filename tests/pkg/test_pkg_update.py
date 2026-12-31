"""Fetching newer packages, against real git repositories and the real commands."""

import subprocess
from contextlib import nullcontext
from pathlib import Path

import pytest

from chief.config import Config
from chief.install import update_guard
from chief.install.commands import main as chief_main
from chief.install.update_tool import register_update_tool
from chief.pkg import CLONED_PACKAGES_DIR, PackageLibrary, cli
from chief.pkg.sync import CloneError, sync_clone
from chief.pkg.update import update_packages
from chief.provider.base import ToolCall
from chief.restart.notice import RestartNotice
from chief.tools import ToolRegistry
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
    git(repo, "commit", "-q", "-m", "change")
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


@pytest.mark.parametrize("text", ["skills: 5", "config_keys: a", "\xff"])
def test_a_bad_manifest_in_the_clone_costs_only_its_package(
    home: Path, packages: Path, text: str
) -> None:
    fetch(packages)
    manifest = packages / "hooked/manifest.yaml"
    manifest.write_bytes(f"name: hooked\n{text}\n".encode("latin-1"))
    commit(packages)
    ok, said = fetch(packages)
    assert ok and "- hooked: it is no longer" in said
    names = [p.name for p in PackageLibrary((CLONED_PACKAGES_DIR,)).scan()]
    assert names == ["notes"]


async def call(
    box: Path, config: Config, sync: SyncSpy, **arguments: object
) -> tuple[str, list[RestartNotice | None]]:
    registry = ToolRegistry()
    requests: list[RestartNotice | None] = []
    register_update_tool(
        registry,
        repo_dir=box,
        request=requests.append,
        outside_turn=nullcontext,
        load=lambda: config,
        sync=sync,
    )
    said = await registry.dispatch(ToolCall(id="1", name="update", arguments=arguments))
    return said, requests


async def test_the_tool_does_core_and_then_the_packages(
    home: Path, packages: Path, box: Path, upstream: Path
) -> None:
    config = Config(update_source=str(upstream), packages_repo=f"file://{packages}")
    fetch(packages)
    _release(upstream, "0.4.0", upstream / "README.md", "four\n")
    commit(packages, hooked__hooks_dot_py="two = 2\n")
    before = _head(box)
    said, requests = await call(box, config, SyncSpy(), packages_only=True)
    assert "moved from" in said and "v0.4.0" not in said
    assert _head(box) == before and requests == []

    newest = commit(packages, hooked__hooks_dot_py="three = 3\n")
    said, requests = await call(box, config, SyncSpy())
    assert said.index("updated to v0.4.0") < said.index("packages: moved")
    assert said.endswith("restarting into it after this turn") and len(requests) == 1
    assert _head(CLONED_PACKAGES_DIR) == newest

    # Packages alone never restart.
    update_guard.marker_path(box).unlink()
    commit(packages, hooked__hooks_dot_py="four = 4\n")
    said, requests = await call(box, config, SyncSpy())
    assert "already up to date" in said and "restart" in said and requests == []


async def test_packages_that_fail_do_not_fail_core(
    home: Path, packages: Path, box: Path, upstream: Path
) -> None:
    config = Config(update_source=str(upstream), packages_repo=f"file://{packages}x")
    release = _release(upstream, "0.4.0", upstream / "README.md", "four\n")
    said, requests = await call(box, config, SyncSpy())
    assert _head(box) == release and len(requests) == 1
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
    assert "is running" in said and "core is not settled" in said
    (box / "README.md").write_text("mine")
    head = _head(box)
    update_guard.write_pending(marker, update_guard.PendingUpdate(head, "a", "b", head))
    said, _ = await call(box, config, SyncSpy())
    assert "core is not settled" in said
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
    assert "notes" not in capsys.readouterr().out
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
    assert "may be out of date" in shown.err and "notes" in shown.out
    with pytest.raises(SystemExit) as stopped:
        cli.main(["update"])
    assert stopped.value.code == 1
