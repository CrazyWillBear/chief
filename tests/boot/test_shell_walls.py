"""Which paths boot hands the shell sandbox as read-only, and the socket wall."""

import logging
import shlex
import stat
import sys
from pathlib import Path

import pytest

from chief.adapters.base import Message
from chief.adapters.socket import SocketAdapter
from chief.boot.tools import build_shell
from chief.boot.walls import (
    core_rules,
    prepare_hidden,
    prepare_read_only,
    private_paths,
)
from chief.config import Config
from chief.config_history import HISTORY_DIR
from chief.decision_records import DECISIONS_DIR
from chief.handover import STATE
from chief.home import code_dir
from chief.persistence.session_dirs import SESSIONS_DIR
from chief.squads.instructions import SQUADS_DIR
from chief.tools.shell.host import TIMEOUT_EXIT_CODE, resolve_shell
from chief.tools.shell.sandbox import build_sandbox
from tests.boot.test_app import boot, make_config, shutdown
from tests.fakes import FakeProvider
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


def test_prepare_read_only(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    config = Config()
    data = tmp_path / config.db_path.parent

    paths = prepare_read_only(config, tmp_path)

    directories = (
        tmp_path / config.classifiers_dir,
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
        tmp_path / "agents",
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
