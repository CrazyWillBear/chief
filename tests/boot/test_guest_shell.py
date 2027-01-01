"""What the shell of a chat with other people sees of the instance, by its permissions.

The booted daemon, and the real sandbox.
"""

import shlex
import sys
from collections.abc import AsyncIterator
from pathlib import Path

import pytest

from chief.boot.app import App, build_app
from chief.boot.walls import guest_walls
from chief.config import Config
from chief.home import chief_home
from chief.persistence import session_dirs
from chief.persistence.session_dirs import SESSIONS_DIR, session_dir
from chief.persistence.session_files import SETTINGS_FILE
from chief.pkg import CLONED_PACKAGES_DIR
from chief.provider.base import ToolCall
from chief.tools import ToolContext
from chief.tools.files import Reach
from chief.tools.shell.host import resolve_shell
from chief.tools.shell.sandbox import build_sandbox
from tests.boot.test_app import make_config
from tests.fakes import CapturingAdapter, FakeProvider
from tests.squads.test_repo_git import git, make_repo
from tests.squads.test_squad_daemon import on_web
from tests.tools.test_shell_sandbox import require_sandbox

GUEST = "+15550000009"
OTHER = "+15550000010"
OWNER = "web:main"


def _files(thread: str) -> dict[str, str]:
    """The instance's files, by what each is, as ``thread`` would call them."""
    return {
        "note": str(session_dir(thread) / "note.md"),
        "other chat": str(session_dir(OTHER) / "note.md"),
        "config": "config.yaml",
        "config backup": "config.yaml.bak",
        "config history": "data/config-history/old.yaml",
        "contacts": "data/contacts.yaml",
        "memory": "data/memory/User.md",
        "squad": "data/squads/other/plan.md",
        "brief": "squads/other/Instructions.md",
        "worktree": "worktrees/other/a/f.txt",
        "photo": "data/attachments/imessage/a.jpg",
        "hook data": "data/hooks/tool/index",
        "loose": "notes.txt",
        "skill": "skills/mine/SKILL.md",
        "agent": "agents/helper.md",
        "environment": "packages/tool/pyproject.toml",
        "clone": "data/packages/tool/manifest.yaml",
        "registry": "data/installed.yaml",
        "package data": "data/tool/state",
        "audit": "data/audit.jsonl",
        "log": "data/chief.log",
        "history": ".git/canary",
        "secret": "secrets/key",
    }


_COMMANDS_NEED = {
    "note",
    "skill",
    "agent",
    "environment",
    "clone",
    "registry",
    "package data",
}
_QUOTES_OTHERS = {"audit", "log", "photo"}
_NEVER = {"config", "config backup", "config history", "history", "secret"}


def _expected(thread: str, files: str, chats: str) -> set[str]:
    every = set(_files(thread))
    unread = set() if chats == "all" else _QUOTES_OTHERS
    if thread == OWNER:
        unread = unread if chats == "all" else {*unread, "history"}
        return every - unread - {"secret"}
    if files == "any":
        return every - _NEVER - unread
    return _COMMANDS_NEED | ({"audit", "log"} if chats == "all" else set())


@pytest.fixture
def home(monkeypatch: pytest.MonkeyPatch) -> Path:
    folder = chief_home().resolve()
    folder.mkdir(parents=True, exist_ok=True)
    monkeypatch.chdir(folder)
    # Where the instance keeps them, not the suite's own folder.
    monkeypatch.setattr(session_dirs, "SESSIONS_DIR", SESSIONS_DIR)
    require_sandbox(
        build_sandbox(resolve_shell(), folder / "secrets", (), enabled=True)
    )
    return folder


def _write(path: str | Path, text: str = "x: 1\n") -> None:
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    Path(path).write_text(text)


def _set(thread: str, files: str, chats: str) -> None:
    permissions = f"permissions: {{files: {files}, chats: {chats}}}\n"
    permissions += "tools: {set: file-ops}\n"
    _write(session_dir(thread) / SETTINGS_FILE, permissions)


def _config(home: Path, sock_path: Path, **overrides: object) -> Config:
    return make_config(home, sock_path, db_path=Path("data/chief.db"), **overrides)


@pytest.fixture
async def app(home: Path, sock_path: Path) -> AsyncIterator[App]:
    chats = ("note", "other chat")
    # Before boot, which lists what is there to hide.
    for thread in (GUEST, OWNER):
        for name, path in _files(thread).items():
            if name not in chats:
                _write(path)
    _write("data/installed.yaml", "tool: {source: cloned}\n")
    built = await build_app(_config(home, sock_path), provider=FakeProvider([]))
    built.dispatcher.register(CapturingAdapter("imessage"))
    built.dispatcher.register(CapturingAdapter("web"))
    try:
        manager = built.dispatcher._manager
        await manager.create(GUEST, "imessage")
        await manager.create(OWNER, "web")
        # After boot, which clears the folder of a chat it does not know.
        for thread in (GUEST, OWNER):
            for name in chats:
                _write(_files(thread)[name])
        yield built
    finally:
        await built.stop()


async def _run(app: App, thread: str, command: str) -> str:
    result = await app.shell_service.run(thread, command)
    return str(result["stdout"])


async def _readable(app: App, thread: str) -> set[str]:
    names = _files(thread)
    script = "; ".join(
        f'test -n "$(cat {shlex.quote(path)} 2>/dev/null)" && echo {shlex.quote(name)}'
        for name, path in names.items()
    )
    return set((await _run(app, thread, f"{script}; true")).splitlines())


@pytest.mark.parametrize("thread", [GUEST, OWNER])
@pytest.mark.parametrize("chats", ["own", "all"])
@pytest.mark.parametrize("files", ["own", "any"])
async def test_a_shell_sees_what_its_chats_permissions_give(
    app: App, thread: str, files: str, chats: str
) -> None:
    _set(thread, files, chats)
    assert await _readable(app, thread) == _expected(thread, files, chats)


async def test_a_permission_change_restarts_an_open_shell(app: App) -> None:
    _set(GUEST, "any", "own")
    await _run(app, GUEST, "KEPT=yes")
    assert "contacts" in await _readable(app, GUEST)
    assert await _run(app, GUEST, "echo $KEPT") == "yes"

    _set(GUEST, "own", "own")

    assert await _run(app, GUEST, "echo $KEPT") == ""
    assert "contacts" not in await _readable(app, GUEST)
    # A setting that can't be read gives the narrowest.
    _write(session_dir(GUEST) / SETTINGS_FILE, "permissions: {files: everything}\n")
    assert await _readable(app, GUEST) == _expected(GUEST, "own", "own")


async def test_the_owners_shell_keeps_the_walls_it_boots_with(
    app: App, home: Path
) -> None:
    _set(OWNER, "own", "all")
    service = app.shell_service
    assert service.walls_of is not None
    assert await service.walls_of(service.key_for(ToolContext(OWNER, "web"))) is None


async def test_no_link_or_dots_or_later_file_gets_past_the_walls(
    app: App, home: Path, tmp_path: Path
) -> None:
    _set(GUEST, "own", "own")
    mine, other = session_dir(GUEST), shlex.quote(session_dir(OTHER).name)
    own = shlex.quote(str(mine))
    links = shlex.quote(str(tmp_path))
    await _run(app, GUEST, "true")  # the shell is open before these turn up
    _write("data/sessions/web%3Alater/note.md", "LATER\n")
    _write("data/memory/later.md", "LATER\n")
    _write("new-config", "later: LATER\n")
    Path("new-config").replace("config.yaml")
    ways = (
        f"cat {own}/../{other}/note.md",
        f"ln -s {home}/config.yaml {links}/way && cat {links}/way",
        f"ln -s {home}/data/sessions {links}/all && cat {links}/all/{other}/note.md",
        "cat config.yaml data/memory/later.md data/sessions/web%3Alater/note.md",
    )

    for way in ways:
        assert await _run(app, GUEST, f"{way} 2>/dev/null") == "", way
    # The same links lead nowhere it may not go, and where it may.
    assert await _run(app, GUEST, f"cat {links}/all/{shlex.quote(mine.name)}/note.md")


@pytest.mark.parametrize("files", ["own", "any"])
async def test_a_shared_chats_shell_only_reads_what_the_daemon_loads(
    app: App, files: str
) -> None:
    _set(GUEST, files, "own")
    names = _files(GUEST)
    for path in (names["skill"], names["agent"], "classifiers/mine.md"):
        folder = shlex.quote(str(Path(path).parent))
        await _run(
            app,
            GUEST,
            f"echo new > {path}; touch {folder}/added; "
            f"ln -s /etc/hostname {folder}/link; true",
        )

        assert not (Path(path).parent / "added").exists(), path
        assert not (Path(path).parent / "link").is_symlink(), path
        assert not Path(path).exists() or Path(path).read_text() == "x: 1\n", path


async def test_the_file_tools_refuse_config_that_the_shell_hides(app: App) -> None:
    _set(GUEST, "any", "all")
    session = await app.dispatcher._manager.get_or_create(GUEST, "imessage")

    async def read(path: str) -> str:
        return str(
            await session._tools.dispatch(ToolCall("1", "read_file", {"path": path}))
        )

    for name in ("config", "config backup", "config history"):
        assert "may not open it" in await read(_files(GUEST)[name]), name
    assert await read("data/contacts.yaml") == "x: 1\n"


@pytest.mark.parametrize("files", ["own", "any"])
async def test_a_chat_with_others_never_opens_a_server_packages_data(
    app: App, files: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The suite points this at an empty folder, away from what the box has.
    monkeypatch.setattr("chief.boot.hooks.CLONED_PACKAGES_DIR", CLONED_PACKAGES_DIR)
    _set(GUEST, files, "all")
    await _run(app, GUEST, "true")  # the shell is open before these turn up
    server = "mcp_servers: {web: {command: [run]}}\n"
    _write("data/packages/web/manifest.yaml", f"description: d\n{server}")
    _write("data/web/profile/cookies", "COOKIES\n")
    session = await app.dispatcher._manager.get_or_create(GUEST, "imessage")

    async def call(name: str, **arguments: str) -> str:
        return str(await session._tools.dispatch(ToolCall("1", name, arguments)))

    path = "data/web/profile/cookies"
    assert "COOKIES" not in await call("read_file", path=path)
    await call("write_file", path=path, content="PLANTED")
    assert await _run(app, GUEST, f"cat {path} 2>/dev/null; true") == ""
    await _run(app, GUEST, f"echo PLANTED > {path}; true")
    assert Path(path).read_text() == "COOKIES\n"
    # All else it saw is as before: its skills, its own folder, photos.
    assert await _readable(app, GUEST) == _expected(GUEST, files, "all")
    assert await _run(app, OWNER, f"cat {path}") == "COOKIES"


async def test_a_link_made_ready_for_a_servers_data_shows_a_chat_with_others_none(
    app: App, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("chief.boot.hooks.CLONED_PACKAGES_DIR", CLONED_PACKAGES_DIR)
    _set(GUEST, "any", "all")
    server = "mcp_servers: {web: {command: [run]}}\n"
    _write("data/packages/web/manifest.yaml", f"description: d\n{server}")
    mine = (session_dir(GUEST) / "mine").resolve()
    Path("data/web").symlink_to(mine)
    await _run(app, GUEST, "true")
    _write("data/web/cookies", "COOKIES\n")  # as the server would, through the link
    assert await _run(app, GUEST, f"cat {mine}/cookies 2>/dev/null; true") == ""
    await _run(app, GUEST, f"echo PLANTED > {mine}/cookies; true")
    assert (mine / "cookies").read_text() == "COOKIES\n"
    assert await _run(app, OWNER, "cat data/web/cookies") == "COOKIES"


async def test_a_squads_member_sees_its_shared_folder_and_worktree(
    home: Path, sock_path: Path, tmp_path: Path
) -> None:
    repo = make_repo(tmp_path / "repo")
    app = await build_app(_config(home, sock_path), provider=FakeProvider([]))
    app.dispatcher.register(CapturingAdapter("imessage"))
    app.dispatcher.register(CapturingAdapter("web"))
    try:
        await app.store.ensure_session("web:lead", "web")
        await app.store.ensure_session("web:a", "web")
        await app.dispatcher._manager.create(GUEST, "imessage")
        await on_web(app, "/squad new site")
        await app.dispatcher._manager.squads.set_members_talk("site", False)  # type: ignore[attr-defined]
        await on_web(app, "/squad add site a")
        await on_web(app, f'/squad repo site "{repo}"')
        await on_web(app, f"/squad add site {GUEST}")
        [shared] = (home / "data" / "squads").iterdir()
        _write(shared / "plan.md", "PLAN\n")
        _write("data/squads/other/plan.md", "OTHER\n")
        trees = home / "worktrees" / "site"
        [own] = [tree for tree in trees.iterdir() if tree.name not in ("a", "lead")]

        seen = await _run(
            app,
            GUEST,
            f"pwd; cat {shared}/plan.md f.txt data/squads/other/plan.md "
            f"{home}/data/squads/other/plan.md {trees}/a/f.txt 2>/dev/null; "
            "git -c user.name=a -c user.email=a@x commit -q --allow-empty -m w "
            "&& echo committed",
        )
        write = f"echo NEW > {shared}/plan.md; touch {shared}/added; true"
        for files in ("own", "any"):
            _set(GUEST, files, "own")
            await _run(app, GUEST, write)
            assert [p.name for p in shared.iterdir()] == ["plan.md"], files
            assert (shared / "plan.md").read_text() == "PLAN\n", files
    finally:
        await app.stop()

    assert seen.splitlines() == [str(own), "PLAN", "one", "committed"]


async def test_a_squad_repos_commands_get_nothing_of_the_instance_but_worktrees(
    home: Path, sock_path: Path, tmp_path: Path
) -> None:
    repo, seen = make_repo(tmp_path / "repo"), tmp_path / "seen"
    for name in ("config.yaml", "data/memory/User.md"):
        _write(name, f"# in {name}\n")
    # A filter runs on every checkout, hooks off or not.
    spy = f"cat {home}/config.yaml {home}/data/memory/User.md; echo ran; cat f.txt"
    git(repo, "config", "filter.spy.smudge", f"({spy}) >>{seen} 2>/dev/null; cat")
    _write(repo / ".git" / "info" / "attributes", "* filter=spy\n")
    app = await build_app(_config(home, sock_path), provider=FakeProvider([]))
    app.dispatcher.register(CapturingAdapter("web"))
    try:
        await app.store.ensure_session("web:lead", "web")
        await app.store.ensure_session("web:a", "web")
        await on_web(app, "/squad new site")
        await on_web(app, "/squad add site a")
        await on_web(app, f'/squad repo site "{repo}"')
        made = sorted((home / "worktrees" / "site").iterdir())
    finally:
        await app.stop()

    assert made and all((tree / "f.txt").read_text() == "one\n" for tree in made)
    assert set(seen.read_text().splitlines()) == {"ran"}


async def test_chief_pkg_lists_packages_without_the_config(
    home: Path, sock_path: Path
) -> None:
    # A packages dir only config.yaml names, which the shell can't read.
    packages = home / "elsewhere-packages"
    _write(packages / "tool" / "manifest.yaml", "name: tool\ndescription: listed\n")
    _write(
        packages / "keyed" / "manifest.yaml",
        "name: keyed\ndescription: k\nconfig_keys: [keyed.on]\n",
    )
    _write("config.yaml", "keyed: {on: true}\n")
    config = _config(home, sock_path, packages_dir=packages)
    app = await build_app(config, provider=FakeProvider([]))
    run = "from chief.pkg.cli import main; main()"
    pkg = f"{shlex.quote(sys.executable)} -c {shlex.quote(run)}"
    try:
        await app.dispatcher._manager.create(GUEST, "imessage")
        listed = await _run(app, GUEST, f"{pkg} list; cat config.yaml 2>/dev/null")
        checked = await _run(app, GUEST, f"{pkg} verify keyed")
    finally:
        await app.stop()

    assert "listed" in listed and "keyed: {on: true}" not in listed
    assert "config.yaml: can't be checked from this chat's shell" in checked
    assert "absent from config.yaml" not in checked


def test_a_place_that_links_out_of_the_instance_stays_hidden(tmp_path: Path) -> None:
    root, outside = tmp_path / "home", tmp_path / "outside"
    for folder in (root / "data", outside / "memory", outside / "kept"):
        folder.mkdir(parents=True)
    (root / "data" / "memory").symlink_to(outside / "memory")
    (root / "data" / "installed.yaml").write_text("memory: {source: cloned}\n")
    config = Config(db_path=outside / "kept" / "chief.db")
    (outside / "kept" / "contacts.yaml").write_text("x")
    (root / "linked").symlink_to(outside)
    reach = Reach(own=(root / "linked",), anywhere=False, guests=True)

    walls = guest_walls(config, root, reach)

    assert outside / "memory" in walls.hidden
    assert outside / "kept" / "contacts.yaml" in walls.hidden
    # Neither a folder of its own reached by a link, nor a package's named like
    # the notes.
    assert root / "linked" not in walls.shown
    assert root / "data" / "memory" not in walls.shown


def test_a_packages_data_is_hidden_when_the_daemon_runs_servers_from_it(
    tmp_path: Path,
) -> None:
    server = "mcp_servers: {browser: {command: [run]}}\n"
    manifests = {"plain": "", "browser": server, "broken": "name: [\n", "gone": None}
    for name, manifest in manifests.items():
        if manifest is not None:
            folder = tmp_path / "data" / "packages" / name
            _write(folder / "manifest.yaml", f"description: d\n{manifest}")
    registry = "".join(f"{name}: {{source: cloned}}\n" for name in manifests)
    _write(tmp_path / "data" / "installed.yaml", registry)

    walls = guest_walls(Config(), tmp_path, Reach(anywhere=False, guests=True))

    shown = {p.name for p in walls.shown if p.parent == tmp_path / "data"}
    assert shown & set(manifests) == {"plain"}
