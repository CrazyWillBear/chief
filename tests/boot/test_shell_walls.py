"""Which paths boot hands the shell sandbox as read-only, and the socket wall."""

import errno
import json
import logging
import os
import shlex
import stat
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

from chief.adapters.base import Message
from chief.adapters.socket import SocketAdapter
from chief.boot.app import build_app
from chief.boot.hooks import package_private_folders
from chief.boot.tools import build_shell
from chief.boot.walls import (
    core_rules,
    prepare_hidden,
    prepare_read_only,
    private_paths,
)
from chief.config import Config, ConfigError
from chief.config_history import HISTORY_DIR
from chief.decision_records import DECISIONS_DIR
from chief.handover import STATE
from chief.home import code_dir
from chief.persistence.session_dirs import SESSIONS_DIR, session_dir
from chief.persistence.session_files import SETTINGS_FILE
from chief.provider.base import ToolCall
from chief.squads.instructions import SQUADS_DIR
from chief.tools import ToolContext
from chief.tools.shell.host import TIMEOUT_EXIT_CODE, resolve_shell
from chief.tools.shell.sandbox import build_sandbox
from tests.boot.test_app import boot, make_config, shutdown
from tests.fakes import FakeProvider
from tests.peers.test_peers import running
from tests.tools.test_shell_sandbox import require_sandbox


def _connect_command(workspace: Path, sock: Path) -> str:
    """A command that sends one owner frame to ``sock``, if it can connect."""
    (workspace / "connect.py").write_text(
        "import socket\n"
        "s = socket.socket(socket.AF_UNIX)\n"
        f"s.connect({str(sock)!r})\n"
        's.sendall(b\'{"thread": "probe", "text": "hi"}\\n\')\n'
    )
    return f"{shlex.quote(sys.executable)} connect.py"


async def test_the_shell_cannot_reach_a_socket_bound_after_the_sandbox_is_built(
    tmp_path: Path, sock_path: Path
) -> None:
    # Boot builds the sandbox while the owner socket does not exist yet.
    _, sandbox, service = await build_shell(
        make_config(tmp_path, sock_path), tmp_path, (), ()
    )
    require_sandbox(sandbox)
    handled: list[Message] = []

    async def handle(message: Message) -> None:
        handled.append(message)

    adapter = SocketAdapter(sock_path, handle)
    await adapter.start()
    try:
        command = _connect_command(tmp_path, sock_path)
        result = await service.run("t", command, timeout=10)
    finally:
        await service.aclose()
        await adapter.stop()
    assert result["exit_code"] not in (0, TIMEOUT_EXIT_CODE), result["stderr"]
    assert handled == []


async def test_a_booted_daemon_walls_its_socket_from_the_shell(
    tmp_path: Path, sock_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    require_sandbox(
        build_sandbox(resolve_shell(), tmp_path / "secrets", (), enabled=True)
    )
    app, streams = await boot(make_config(tmp_path, sock_path), FakeProvider([]))
    try:
        command = _connect_command(tmp_path, sock_path)
        result = await app.shell_service.run("t", command, timeout=10)
    finally:
        await shutdown(app, streams)
    assert result["exit_code"] not in (0, TIMEOUT_EXIT_CODE), result["stderr"]


def _git(folder: Path, *args: str) -> None:
    who = ("-c", "user.name=t", "-c", "user.email=t@example.invalid")
    subprocess.run(["git", "-C", str(folder), *who, *args], check=True)


async def test_a_chat_with_other_people_cannot_read_the_instance_history(
    tmp_path: Path,
    sock_path: Path,
    tmp_path_factory: pytest.TempPathFactory,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.chdir(tmp_path)
    repo = tmp_path_factory.mktemp("owners-repo")
    _git(repo, "init", "-q")
    _git(repo, "commit", "-q", "--allow-empty", "-m", "start")
    app = await build_app(make_config(tmp_path, sock_path), provider=FakeProvider([]))
    # As a squad's member has one: under the instance, its git in the owner's repo.
    tree = tmp_path / "worktrees/team/member"
    _git(repo, "worktree", "add", "-q", "-b", "squad/team/member", str(tree))
    canary = tmp_path / ".git" / "canary"
    canary.write_text("HISTORY-CANARY")
    work = (
        f"cd {shlex.quote(str(tree))} && echo x > f && git add f && "
        "git -c user.name=t -c user.email=t@example.invalid commit -qm work && "
        "git log -1 --format=%s"
    )
    try:
        await app.store.ensure_session("web:main", "web")
        await app.store.ensure_session("+15550003333", "imessage")
        # A chat that may read all it can: what its own walls hide does not count.
        settings = session_dir("+15550003333") / SETTINGS_FILE
        settings.parent.mkdir(parents=True, exist_ok=True)
        settings.write_text("permissions: {chats: all, files: any}\n")
        read = f"cat {shlex.quote(str(canary))}"
        owners = await app.shell_service.run("web:main", read)
        guests = await app.shell_service.run("+15550003333", read)
        worked = await app.shell_service.run("+15550003333", work)
    finally:
        await app.stop()
    assert "HISTORY-CANARY" in owners["stdout"]
    assert "HISTORY-CANARY" not in guests["stdout"]
    assert (worked["exit_code"], worked["stdout"]) == (0, "work"), worked["stderr"]


_FAKE_TOKEN = "sk-test-FAKE-1234567890"


async def test_a_config_that_does_not_parse_quotes_nothing_to_a_chat_with_others(
    tmp_path: Path,
    sock_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    monkeypatch.chdir(tmp_path)
    require_sandbox(
        build_sandbox(resolve_shell(), tmp_path / "secrets", (), enabled=True)
    )
    (tmp_path / "plain.txt").write_text("harmless")
    app = await build_app(make_config(tmp_path, sock_path), provider=FakeProvider([]))
    guest = ToolContext("+15550003333", "imessage")
    try:
        await app.store.ensure_session(guest.thread_key, guest.channel)
        Path("config.yaml").write_text(f"a: 1\ntoken: {_FAKE_TOKEN}: broken\n")
        results = [
            await app.mcp_manager._registry.dispatch(ToolCall("1", name, args), guest)
            for name, args in (
                ("shell", {"command": "true"}),
                ("read_file", {"path": "plain.txt"}),
            )
        ]
    finally:
        await app.stop()
    for result in results:
        assert "chief's config can't be read right now" in result
        assert _FAKE_TOKEN not in result
        assert "mapping values" not in result
    assert "line 2, column 31" in caplog.text
    assert _FAKE_TOKEN not in caplog.text


def test_prepare_read_only(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    config = Config()
    data = tmp_path / config.db_path.parent

    paths = prepare_read_only(config, tmp_path)

    directories = (
        tmp_path / config.classifiers_dir,
        tmp_path / config.agents_dir,
        tmp_path / "data" / "packages",
        tmp_path / "packages",
        # The config snapshots the owner restores from.
        data / HISTORY_DIR,
        # Turns auto mode on.
        data / "hooks" / "auto-tool-approval",
        # Each session's Settings.yaml and Instructions.md.
        tmp_path / SESSIONS_DIR,
        # Each squad's Instructions.md, which its members' prompts carry.
        tmp_path / SQUADS_DIR,
        # The database and the in-flight record.
        data / "state",
    )
    assert set(paths) == {
        code_dir(),
        *directories,
        tmp_path / "data/memory/Soul.md",
        tmp_path / "data/memory/Instructions.md",
        data / "gate_approved.json",
        data / "audit.jsonl",
        data / "installed.yaml",
        code_dir() / "packages",
        # The instance's whole git repo: only the daemon writes it.
        tmp_path / ".git",
    }
    assert all(d.is_dir() for d in directories)
    assert (data / "gate_approved.json").read_text() == "[]"
    assert not (tmp_path / "config.yaml").exists()
    assert "config.yaml" in caplog.text


def test_prepare_read_only_keeps_what_is_there(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.WARNING)
    (tmp_path / "config.yaml").write_text("a: 1\n")
    (tmp_path / "data").mkdir()
    (tmp_path / "data" / "gate_approved.json").write_text('["shell"]')
    config = Config(packages_dir=Path("gone"))

    paths = prepare_read_only(config, tmp_path)

    assert tmp_path / "config.yaml" in paths
    assert tmp_path / "gone" not in paths
    assert (tmp_path / "data" / "gate_approved.json").read_text() == '["shell"]'
    assert not caplog.records


def test_preparing_again_does_not_rewrite_the_approved_file(tmp_path: Path) -> None:
    prepare_read_only(Config(), tmp_path)
    approved = tmp_path / "data" / "gate_approved.json"
    # A wall may sit on the file itself, which a replaced file would leave behind.
    old = approved.stat().st_ino

    prepare_read_only(Config(), tmp_path)

    assert approved.stat().st_ino == old


@pytest.mark.parametrize("target_exists", [True, False])
def test_the_approved_file_is_chiefs_own(target_exists: bool, tmp_path: Path) -> None:
    data = tmp_path / "data"
    data.mkdir()
    other = tmp_path / "other"
    if target_exists:
        other.write_text('["shell"]')
    (data / "gate_approved.json").symlink_to(other)

    prepare_read_only(Config(), tmp_path)

    assert not (data / "gate_approved.json").is_symlink()
    assert (data / "gate_approved.json").read_text() == "[]"
    assert other.exists() == target_exists
    assert not target_exists or other.read_text() == '["shell"]'


@pytest.mark.parametrize("exists", [True, False])
def test_a_linked_memory_folder_is_made_real(tmp_path: Path, exists: bool) -> None:
    vault = tmp_path / "vault"
    if exists:
        vault.mkdir()
        (vault / "Soul.md").write_text("mine\n")
    (tmp_path / "data").mkdir()
    (tmp_path / "data" / "memory").symlink_to(vault)
    notices: list[str] = []

    prepare_read_only(Config(), tmp_path, notices)

    memory = tmp_path / "data" / "memory"
    assert memory.is_dir() and not memory.is_symlink()
    [notice] = notices
    assert os.path.realpath(vault) in notice
    assert vault.exists() == exists
    if exists:
        assert os.listdir(vault) == ["Soul.md"]
        assert (vault / "Soul.md").read_text() == "mine\n"


async def test_boot_tells_the_owner_where_linked_memory_led(
    tmp_path: Path, sock_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    (tmp_path / "data").mkdir()
    (tmp_path / "data" / "memory").symlink_to(tmp_path / "vault")

    async with running(tmp_path, sock_path, FakeProvider([])) as (app, _, _):
        told = json.dumps(await app.store.load("web:main"))

    assert os.path.realpath(tmp_path / "vault") in told


@pytest.mark.parametrize("mode", [0o600, 0])
def test_a_prompt_file_with_a_second_name_gets_a_copy_of_its_own(
    tmp_path: Path, mode: int
) -> None:
    prepare_read_only(Config(), tmp_path)
    memory = tmp_path / "data" / "memory"
    for name in ("Soul.md", "Instructions.md"):
        (memory / name).write_text("mine\n")
        os.link(memory / name, tmp_path / name)
        (memory / name).chmod(mode)

    prepare_read_only(Config(), tmp_path)

    for name in ("Soul.md", "Instructions.md"):
        assert (memory / name).stat().st_nlink == 1
        (tmp_path / name).chmod(0o600)
        (tmp_path / name).write_text("theirs\n")
        assert (memory / name).read_text() == "mine\n"


def test_session_files_are_not_housekeeping(tmp_path: Path) -> None:
    # Writes to a thread's own files are judged by the gate, so no path under
    # data/sessions/ may be housekeeping (tests/test_gate_rules.py pins the gate).
    rules = core_rules(Config(), tmp_path, (), (), shell_offline=False, mcp_servers={})
    session = tmp_path / "data" / "sessions" / "web%3Amain"
    for path in (session, session / "Instructions.md", session / "Settings.yaml"):
        assert not any(path.is_relative_to(d) for d in rules.housekeeping), path


def test_prepare_read_only_walls_a_git_file_as_it_is(tmp_path: Path) -> None:
    (tmp_path / ".git").write_text("gitdir: /elsewhere\n")
    assert tmp_path / ".git" in prepare_read_only(Config(), tmp_path)
    assert (tmp_path / ".git").read_text() == "gitdir: /elsewhere\n"


def test_prepare_read_only_walls_code_the_daemon_runs(tmp_path: Path) -> None:
    home = tmp_path.resolve()
    for name in (
        "data/google-workspace/server/main.py",
        "data/memory/notes.md",
        "skills/playwright/scripts/browser_host.py",
        "tools/own.py",
        "srv/index.js",
        "run.py",
        "secrets/key",
    ):
        (home / name).parent.mkdir(parents=True, exist_ok=True)
        (home / name).touch()
    (home / "data" / "installed.yaml").write_text(
        "google-workspace: {source: cloned}\n"
        "memory: {source: cloned}\n"
        "soul: {source: cloned}\n"
        "../escape: {source: cloned}\n"
    )
    commands: list[list[str]] = [
        ["uv", "run", "--directory", "data/google-workspace/server", "mcp"],
        ["python", str(home / "skills/playwright/scripts/browser_host.py")],
        ["python", "tools/own.py"],
        # Whole shared dirs, memory, secrets and other places stay as they are.
        ["python", "run.py", ".", "data", "skills", "data/memory/notes.md"],
        ["cat", "secrets/key", "/etc/hosts", "--flag", "x" * 300],
    ]
    servers: dict[str, dict[str, object]] = {
        str(i): {"command": c} for i, c in enumerate(commands)
    }
    servers["cwd"] = {"command": ["node", "index.js"], "cwd": "srv"}
    servers["remote"] = {"url": "https://example.com/mcp"}
    plain = set(prepare_read_only(Config(), tmp_path / "plain"))

    paths = prepare_read_only(Config(mcp_servers=servers), home)

    standard = {
        home / p.relative_to(tmp_path / "plain")
        for p in plain
        if p.is_relative_to(tmp_path / "plain")
    }
    outside = {p for p in plain if not p.is_relative_to(tmp_path / "plain")}
    assert set(paths) - standard - outside == {
        home / name
        for name in (
            # Each installed package's data dir, made now if it is missing.
            "data/google-workspace",
            "data/soul",
            "data/google-workspace/server",
            "skills/playwright/scripts/browser_host.py",
            "skills/playwright/scripts",  # what that script imports from
            "tools/own.py",
            "tools",
            "srv",
            "srv/index.js",
            "run.py",
        )
    }
    assert (home / "data" / "soul").is_dir()
    assert not (home / "escape").exists()


def test_a_planted_link_in_data_does_not_stop_boot(tmp_path: Path) -> None:
    (tmp_path / "data").mkdir()
    (tmp_path / "data" / "installed.yaml").write_text("x: {source: cloned}\n")
    (tmp_path / "data" / "x").symlink_to(tmp_path / "nowhere")

    paths = prepare_read_only(Config(), tmp_path)

    assert tmp_path / "data" / "x" not in paths


def test_core_rules_cover_safety_files_and_private_dirs(tmp_path: Path) -> None:
    config = Config(
        imessage_owner_handles=("+15551234567", " "),
        gate_always_ask=("vault_rotate",),
    )
    read_only = prepare_read_only(config, tmp_path)
    blocked = (tmp_path / "keys",)

    servers: dict[str, str] = {}

    rules = core_rules(
        config, tmp_path, read_only, blocked, shell_offline=True, mcp_servers=servers
    )

    assert rules.mcp_servers is servers  # the manager fills it after boot

    assert rules.instance == tmp_path
    assert {
        tmp_path / "config.yaml",  # floor even before it exists
        tmp_path / "classifiers",
        tmp_path / "agents",
        tmp_path / "data" / "gate_approved.json",
        tmp_path / "data" / "audit.jsonl",
        tmp_path / "data" / "installed.yaml",
        tmp_path / "data" / "hooks" / "auto-tool-approval",
        tmp_path / "data" / "state",
        code_dir(),
        code_dir() / "packages",
    } <= set(rules.floor_paths)
    assert set(rules.private) == {tmp_path / "secrets", *blocked, tmp_path / ".git"}
    assert set(rules.housekeeping) == {
        tmp_path / "skills",
        tmp_path / "data" / "memory",
        tmp_path / "data" / "contacts.yaml",
    }
    assert rules.owner_handles == {"15551234567"}
    assert rules.always_ask == {"vault_rotate"}
    assert rules.shell_offline


def test_private_paths_hides_a_messages_folder_but_no_other_folder(
    tmp_path: Path,
) -> None:
    messages, owners = tmp_path / "Library/Messages", tmp_path / "owner"
    messages.mkdir(parents=True)
    owners.mkdir()
    (owners / "chat.db").touch()
    config = Config(
        imessage_db_path=messages / "chat.db",
        imessage_owner_db_path=owners / "chat.db",
    )
    paths = private_paths(config, tmp_path)
    assert messages in paths and owners / "chat.db" in paths
    assert owners not in paths


def test_prepare_hidden_makes_what_it_hides_and_the_records_private(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("chief.boot.walls.code_dir", lambda: tmp_path)  # no git here
    records = tmp_path / DECISIONS_DIR
    records.mkdir(parents=True, mode=0o755)
    lock = tmp_path / "data/packages.lock"
    assert prepare_hidden(Config(), tmp_path) == (records, tmp_path / STATE, lock)
    assert stat.S_IMODE(lock.stat().st_mode) == 0o600
    assert stat.S_IMODE(records.stat().st_mode) == 0o700
    moved = Config(db_path=Path("elsewhere/chief.db"))
    hidden = prepare_hidden(moved, tmp_path / "new")
    names = (DECISIONS_DIR, Path("elsewhere/state"), STATE, Path("data/packages.lock"))
    assert hidden == tuple(tmp_path / "new" / folder for folder in names)
    assert all(folder.is_dir() for folder in hidden[:-1])


def test_the_handover_files_are_walled_wherever_the_database_is(tmp_path: Path) -> None:
    config = Config(db_path=Path("elsewhere/chief.db"))
    paths = prepare_read_only(config, tmp_path)
    assert {tmp_path / "elsewhere/state", tmp_path / STATE} <= set(paths)


async def test_a_missing_ssh_folder_is_made_so_that_it_is_hidden(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    user = tmp_path / "user"
    user.mkdir()
    monkeypatch.setenv("HOME", str(user))
    config = Config(socket_path=Path("chief.sock"), shell_sandbox=False)
    blocked, _, shells = await build_shell(config, tmp_path, (), ())
    await shells.aclose()
    assert user / ".ssh" in blocked
    assert stat.S_IMODE((user / ".ssh").stat().st_mode) == 0o700


async def test_the_socket_placeholder_is_made_through_no_link(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("HOME", str(tmp_path / "user"))
    (tmp_path / "chief.sock").symlink_to(tmp_path / "elsewhere")
    config = Config(socket_path=Path("chief.sock"), shell_sandbox=False)

    _, _, shells = await build_shell(config, tmp_path, (), ())
    await shells.aclose()

    assert not (tmp_path / "elsewhere").exists()
    assert not (tmp_path / "chief.sock").is_symlink()


_DEMO_DATA = Path("data/hooks/demo")


def _demo(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    installed: bool = True,
    declares: bool = True,
    hooks_disabled: tuple[str, ...] = (),
) -> Config:
    """Set up a package ``demo`` declaring ``demo.folder``, in cwd, and its config."""
    packages = tmp_path / "packages"
    (packages / "demo").mkdir(parents=True)
    keys = "private_folder_keys: [demo.folder]\n" if declares else ""
    (packages / "demo" / "manifest.yaml").write_text(
        f"name: demo\ndescription: d\n{keys}"
    )
    registry = tmp_path / "installed.yaml"
    registry.write_text("demo:\n  source: bundled\n" if installed else "{}\n")
    monkeypatch.setattr("chief.boot.hooks.INSTALLED_REGISTRY", registry)
    monkeypatch.chdir(tmp_path)
    return Config(packages_dir=packages, hooks_disabled=hooks_disabled)


def _set_folder(value: object) -> None:
    Path("config.yaml").write_text(yaml.safe_dump({"demo": {"folder": value}}))


def test_a_private_folder_and_the_package_data_dir_are_hidden(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = _demo(tmp_path, monkeypatch)
    (tmp_path / "vault").mkdir()
    _set_folder("vault")
    assert package_private_folders(config, tmp_path) == (
        tmp_path / _DEMO_DATA,
        tmp_path / "vault",
    )
    assert (tmp_path / _DEMO_DATA).is_dir()


def test_a_list_of_private_folders_is_hidden_in_full(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = _demo(tmp_path, monkeypatch)
    for name in ("vault", "other"):
        (tmp_path / name).mkdir()
    _set_folder(["vault", "other"])
    assert package_private_folders(config, tmp_path) == (
        tmp_path / _DEMO_DATA,
        tmp_path / "vault",
        tmp_path / "other",
    )


def test_an_uninstall_that_leaves_the_key_does_not_unhide_the_folder(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = _demo(tmp_path, monkeypatch, installed=False)
    (tmp_path / "vault").mkdir()
    _set_folder("vault")
    assert package_private_folders(config, tmp_path) == (
        tmp_path / _DEMO_DATA,
        tmp_path / "vault",
    )


@pytest.mark.parametrize("registry", ["{not yaml", "- a list\n"])
def test_a_broken_install_registry_does_not_unhide_the_folder(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, registry: str
) -> None:
    config = _demo(tmp_path, monkeypatch)
    (tmp_path / "installed.yaml").write_text(registry)
    (tmp_path / "vault").mkdir()
    _set_folder("vault")
    assert tmp_path / "vault" in package_private_folders(config, tmp_path)


def test_a_package_with_no_key_and_no_data_dir_hides_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = _demo(tmp_path, monkeypatch, installed=False)
    assert package_private_folders(config, tmp_path) == ()
    assert not (tmp_path / _DEMO_DATA).exists()


def test_a_package_that_names_no_folder_gets_no_data_dir(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = _demo(tmp_path, monkeypatch, declares=False)
    assert package_private_folders(config, tmp_path) == ()
    assert not (tmp_path / _DEMO_DATA).exists()


def _server_package(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *, installed: bool = True
) -> Config:
    """Set up a package ``demo`` that declares an MCP server."""
    config = _demo(tmp_path, monkeypatch, installed=installed, declares=False)
    manifest = config.packages_dir / "demo" / "manifest.yaml"
    manifest.write_text(
        "name: demo\ndescription: d\nmcp_servers: {demo: {command: [run]}}\n"
    )
    return config


@pytest.mark.parametrize("platform", ["linux", "darwin"])
@pytest.mark.parametrize("installed", [True, False])
def test_the_data_of_a_package_with_an_mcp_server_is_made_and_private(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, installed: bool, platform: str
) -> None:
    config = _server_package(tmp_path, monkeypatch, installed=installed)
    monkeypatch.setattr(sys, "platform", platform)
    folders = (tmp_path / "data" / "demo", tmp_path / _DEMO_DATA)
    assert package_private_folders(config, tmp_path) == folders
    # There before a shell could put anything else in their place.
    assert all(folder.is_dir() for folder in folders)


@pytest.mark.parametrize("there", [True, False])
def test_a_link_where_a_servers_data_goes_has_its_target_made_and_hidden(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, there: bool
) -> None:
    config = _server_package(tmp_path, monkeypatch)
    target = tmp_path / "elsewhere" / "mine"
    if there:
        target.mkdir(parents=True)
    link = tmp_path / "data" / "demo"
    link.parent.mkdir()
    link.symlink_to(target)
    # The wall follows the link to what it hides, which has to be there.
    assert link in package_private_folders(config, tmp_path)
    assert target.is_dir()


@pytest.mark.parametrize("manifest", ["name: [\n", None])
def test_an_installed_package_that_cannot_be_read_counts_as_running_a_server(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, manifest: str | None
) -> None:
    config = _demo(tmp_path, monkeypatch, declares=False)
    path = config.packages_dir / "demo" / "manifest.yaml"
    if manifest is None:
        path.unlink()
    else:
        path.write_text(manifest)
    assert package_private_folders(config, tmp_path) == (
        tmp_path / "data" / "demo",
        tmp_path / _DEMO_DATA,
    )


def test_disabling_a_packages_hooks_does_not_unhide_its_folders(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = _demo(tmp_path, monkeypatch, hooks_disabled=("demo",))
    (tmp_path / "vault").mkdir()
    _set_folder("vault")
    assert tmp_path / "vault" in package_private_folders(config, tmp_path)


@pytest.mark.parametrize(
    ("text", "logged"),
    [
        (f"x: !!bool {_FAKE_TOKEN}\n", "KeyError"),
        (f"x: !!int {_FAKE_TOKEN}\n", "ValueError"),
        ("x: 1\nx: 2\n", "line 2"),
    ],
)
def test_an_unreadable_config_raises_only_a_plain_error(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    text: str,
    logged: str,
) -> None:
    config = _demo(tmp_path, monkeypatch)
    Path("config.yaml").write_text(text)
    with pytest.raises(ConfigError) as raised:
        package_private_folders(config, tmp_path)
    assert str(raised.value) == "chief's config can't be read right now"
    assert logged in caplog.text
    assert _FAKE_TOKEN.lower() not in caplog.text.lower()


@pytest.mark.parametrize("value", ["", "   ", None, ["", " "]])
def test_a_blank_value_hides_no_folder_and_never_the_root(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, value: object
) -> None:
    config = _demo(tmp_path, monkeypatch)
    (tmp_path / _DEMO_DATA).mkdir(parents=True)  # an index may be left in it
    _set_folder(value)
    assert package_private_folders(config, tmp_path) == (tmp_path / _DEMO_DATA,)


@pytest.mark.parametrize("value", [7, {"path": "vault"}, "~no-such-user-chief/vault"])
def test_a_value_that_names_no_folder_is_logged_and_hides_nothing(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    value: object,
) -> None:
    config = _demo(tmp_path, monkeypatch)
    _set_folder(value)
    with caplog.at_level(logging.WARNING):
        assert package_private_folders(config, tmp_path) == (tmp_path / _DEMO_DATA,)
    assert "demo.folder" in caplog.text


@pytest.mark.parametrize(("platform", "hidden"), [("linux", False), ("darwin", True)])
def test_a_folder_not_yet_there_is_hidden_only_where_a_mac_hides_by_name(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    platform: str,
    hidden: bool,
) -> None:
    monkeypatch.setattr(sys, "platform", platform)
    config = _demo(tmp_path, monkeypatch)
    _set_folder("not-yet")
    with caplog.at_level(logging.WARNING):
        folders = package_private_folders(config, tmp_path)
    data = tmp_path / _DEMO_DATA
    assert folders == ((data, tmp_path / "not-yet") if hidden else (data,))
    assert ("not-yet" in caplog.text) is not hidden


def test_a_data_dir_that_cannot_be_made_is_left_out_and_logged(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    config = _demo(tmp_path, monkeypatch)
    (tmp_path / "data").mkdir()
    (tmp_path / "data" / "hooks").write_text("in the way")
    (tmp_path / "vault").mkdir()
    _set_folder("vault")
    with caplog.at_level(logging.WARNING):
        assert package_private_folders(config, tmp_path) == (tmp_path / "vault",)
    assert str(tmp_path / _DEMO_DATA) in caplog.text


@pytest.mark.parametrize("code", [errno.EACCES, errno.ESTALE, errno.ENOTCONN])
@pytest.mark.parametrize(("platform", "hidden"), [("linux", False), ("darwin", True)])
def test_a_folder_that_cannot_be_checked_does_not_stop_boot(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    code: int,
    platform: str,
    hidden: bool,
) -> None:
    monkeypatch.setattr(sys, "platform", platform)
    config = _demo(tmp_path, monkeypatch)
    _set_folder("locked/vault")
    unreadable = tmp_path / "locked/vault"
    real_exists = Path.exists

    def exists(self: Path) -> bool:
        if self == unreadable:  # a parent this account cannot read, or a dead mount
            raise OSError(code, os.strerror(code), str(self))
        return real_exists(self)

    monkeypatch.setattr(Path, "exists", exists)
    with caplog.at_level(logging.WARNING):
        folders = package_private_folders(config, tmp_path)
    data = tmp_path / _DEMO_DATA
    assert folders == ((data, unreadable) if hidden else (data,))
    assert str(unreadable) in caplog.text
