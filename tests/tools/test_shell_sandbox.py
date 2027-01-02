"""The shell sandbox: shell commands cannot read secrets/ or blocked paths."""

import asyncio
import getpass
import logging
import os
import shlex
import socket
import sqlite3
import subprocess
import sys
from collections.abc import Callable, Sequence
from contextlib import closing
from functools import partial
from pathlib import Path
from typing import Any

import pytest

from chief.approvals import Approval
from chief.audit import AuditLog
from chief.boot.walls import prepare_hidden, prepare_read_only
from chief.config import Config
from chief.gate import GatedTools
from chief.gate_policy import GatePolicy
from chief.gate_text import hook_denied
from chief.handover import LOCK
from chief.home import code_dir
from chief.hooks.pretool import PreTool, Ruling, Verdict
from chief.install import update_guard
from chief.instance_lock import acquire_instance_lock
from chief.persistence.state_dir import enter_state_dir
from chief.private_file import write_private
from chief.provider.base import ToolCall
from chief.restart.inflight import INFLIGHT_FILE, InflightLog
from chief.tools import ToolContext, ToolRegistry
from chief.tools.shell.host import TIMEOUT_EXIT_CODE, resolve_shell
from chief.tools.shell.network import NetworkRules
from chief.tools.shell.notice import SandboxNotice
from chief.tools.shell.sandbox import (
    SANDBOXED_ENV,
    GitBox,
    Sandbox,
    blocked_dirs,
    build_sandbox,
    git_box,
    probe_sandbox,
    sandbox_prefix,
)
from chief.tools.shell.service import ShellService, register_shell_tool
from chief.tools.shell.walls import Walls, renamable_ancestors


def _which(name: str) -> str:
    return f"/usr/bin/{name}"


def _resolvers(monkeypatch: pytest.MonkeyPatch, *paths: Path) -> None:
    monkeypatch.setattr("chief.tools.shell.walls.SYSTEM_RESOLVERS", paths)


def _pairs(prefix: tuple[str, ...], flag: str) -> list[str]:
    """The destinations of every ``flag SRC DEST`` mount in the prefix."""
    return [prefix[i + 2] for i, arg in enumerate(prefix) if arg == flag]


def test_macos_prefix_denies_dirs_socket_and_signals(tmp_path: Path) -> None:
    a, b, sock = tmp_path / "secrets", tmp_path / "ssh", tmp_path / "chief.sock"
    prefix = sandbox_prefix((a, b), (sock,), ("OPENROUTER_API_KEY",), "darwin", _which)
    assert prefix[:6] == (
        "/usr/bin/env",
        "-u",
        "OPENROUTER_API_KEY",
        f"{SANDBOXED_ENV}=1",
        "UV_NO_SYNC=1",
        "/usr/bin/sandbox-exec",
    )
    assert f"P0={a.resolve()}" in prefix and f"P1={b.resolve()}" in prefix
    assert f"S0={sock.resolve()}" in prefix
    profile = prefix[prefix.index("-p") + 1]
    assert (
        "(deny file-read-data file-write* file-link file-clone "
        '(subpath (param "P0")) (subpath (param "P1")))'
    ) in profile
    assert "(deny signal (target others))" in profile
    # The last matching rule wins, so the shell's own programs stay open to it.
    deny, allow = "(deny mach-priv-task-port (target others))", "(target same-sandbox)"
    assert f"{deny}(allow mach-priv-task-port {allow})" in profile
    # macOS refuses the read only when both are denied.
    assert '(deny sysctl-read (sysctl-name-prefix "kern.procargs"))' in profile
    deny = "(deny process-info-pidinfo)"
    assert f"{deny}(allow process-info-pidinfo {allow})" in profile
    assert '(path-literal (param "S0"))' in profile


def test_linux_prefix_isolates_pids_and_masks_read_only(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("XDG_RUNTIME_DIR", raising=False)
    _resolvers(monkeypatch)
    folder = tmp_path / "secrets"
    sock = tmp_path / "chief.sock"
    sock.write_text("")
    prefix = sandbox_prefix((folder,), (sock,), (), "linux", _which)
    # The folder's parents, so that renaming one can't expose it.
    parents = renamable_ancestors([folder.resolve()])
    binds = [arg for p in parents for arg in ("--bind", str(p), str(p))]
    assert prefix == (
        "/usr/bin/env",
        f"{SANDBOXED_ENV}=1",
        "UV_NO_SYNC=1",
        "/usr/bin/bwrap",
        "--dev-bind",
        "/",
        "/",
        "--unshare-pid",
        "--unshare-net",
        "--die-with-parent",
        "--proc",
        "/proc",
        *binds,
        "--tmpfs",
        str(folder.resolve()),
        "--remount-ro",
        str(folder.resolve()),
        "--ro-bind",
        "/dev/null",
        str(sock),
        "--",
    )


def test_linux_prefix_hides_the_user_bus_and_systemd(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / "systemd").mkdir()
    (tmp_path / "bus").write_text("")
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(tmp_path))
    prefix = sandbox_prefix((), (), (), "linux", _which)
    assert str(tmp_path / "systemd") in prefix
    assert prefix[prefix.index(str(tmp_path / "bus")) - 1] == "/dev/null"


def test_linux_prefix_binds_ancestors_then_read_only(tmp_path: Path) -> None:
    inst, code = tmp_path / "inst", tmp_path / "code"
    inst.mkdir()
    (code / "sub").mkdir(parents=True)
    (inst / "config.yaml").write_text("a: 1\n")
    prefix = sandbox_prefix(
        (),
        platform="linux",
        which=_which,
        read_only=(inst / "config.yaml", code, code / "sub"),
    )
    ancestors, walls = _pairs(prefix, "--bind"), _pairs(prefix, "--ro-bind")
    assert str(inst) in ancestors and str(tmp_path) in ancestors
    assert not any(Path(a).is_relative_to(code) for a in ancestors)
    assert str(inst / "config.yaml") in walls and str(code) in walls
    last_bind = max(i for i, arg in enumerate(prefix) if arg == "--bind")
    assert last_bind < prefix.index("--ro-bind")


def test_linux_masks_system_resolvers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("XDG_RUNTIME_DIR", raising=False)
    folder, sock = tmp_path / "resolve", tmp_path / "nscd.socket"
    folder.mkdir()
    sock.write_text("")
    _resolvers(monkeypatch, folder, sock, tmp_path / "absent")
    prefix = sandbox_prefix((), platform="linux", which=_which)
    at = prefix.index("--tmpfs")
    assert prefix[at : at + 4] == ("--tmpfs", str(folder), "--remount-ro", str(folder))
    assert prefix[prefix.index(str(sock)) - 2 :][:2] == ("--ro-bind", "/dev/null")
    assert str(tmp_path / "absent") not in prefix


def test_linux_network_prefix_keeps_every_other_wall(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("XDG_RUNTIME_DIR", raising=False)
    resolver, sock = tmp_path / "resolve", tmp_path / "chief.sock"
    resolver.mkdir()
    sock.write_text("")
    _resolvers(monkeypatch, resolver)
    code = tmp_path / "code"
    code.mkdir()
    prefix = sandbox_prefix(
        (), (sock,), platform="linux", which=_which, read_only=(code,), network=True
    )
    assert "--unshare-net" not in prefix and "--unshare-pid" in prefix
    assert str(resolver) not in prefix
    assert str(code) in _pairs(prefix, "--ro-bind")
    assert str(sock) in _pairs(prefix, "--ro-bind")


def test_macos_offline_denies_apple_events_and_launching_apps(tmp_path: Path) -> None:
    prefix = sandbox_prefix((), platform="darwin", which=_which)
    profile = prefix[prefix.index("-p") + 1]
    assert "(deny appleevent-send)" in profile
    assert "(deny lsopen)" in profile


@pytest.mark.parametrize("apps", [False, True])
def test_macos_opens_other_apps_only_where_asked(apps: bool) -> None:
    prefix = sandbox_prefix(
        (), platform="darwin", which=_which, network=True, apps=apps
    )
    profile = prefix[prefix.index("-p") + 1]
    assert "(deny network-outbound)" not in profile
    assert ("(deny appleevent-send)" not in profile) is apps
    assert ("(deny lsopen)" not in profile) is apps


@pytest.mark.parametrize("network", [False, True])
def test_macos_prefix_denies_launchd_jobs_either_way(
    tmp_path: Path, network: bool
) -> None:
    # launchctl submit or bootstrap starts a command outside the walls, as
    # systemd-run does on Linux, so the grant never reopens it.
    prefix = sandbox_prefix((), platform="darwin", which=_which, network=network)
    profile = prefix[prefix.index("-p") + 1]
    assert "(deny job-creation)" in profile


def test_macos_network_prefix_keeps_the_socket_deny(tmp_path: Path) -> None:
    prefix = sandbox_prefix(
        (tmp_path / "secrets",),
        (tmp_path / "chief.sock",),
        platform="darwin",
        which=_which,
        network=True,
    )
    profile = prefix[prefix.index("-p") + 1]
    assert "(deny network-outbound)" not in profile
    assert "com.apple.dnssd.service" not in profile
    assert (
        '(deny network-outbound (remote unix-socket (path-literal (param "S0"))))'
    ) in profile
    assert "(deny file-read-data" in profile


def test_linux_prefix_reopens_writable_inside_read_only(tmp_path: Path) -> None:
    root = tmp_path / "inst"
    (root / ".git").mkdir(parents=True)
    prefix = sandbox_prefix(
        (tmp_path / "secrets",),
        platform="linux",
        which=_which,
        read_only=(root,),
        writable=(root / ".git",),
    )
    git_dir = str(root / ".git")
    assert git_dir in _pairs(prefix, "--bind")
    reopened = next(
        i
        for i, arg in enumerate(prefix)
        if arg == "--bind" and prefix[i + 1] == git_dir
    )
    walled = prefix.index("--ro-bind")
    assert prefix[walled + 1] == str(root)
    # After the wall it opens, before the masks a later bind would cover.
    assert walled < reopened < prefix.index("--tmpfs")


def test_macos_prefix_reopens_writable_inside_read_only(tmp_path: Path) -> None:
    root = tmp_path / "inst"
    prefix = sandbox_prefix(
        (),
        platform="darwin",
        which=_which,
        read_only=(root,),
        writable=(root / ".git",),
    )
    assert f"W0={(root / '.git').resolve()}" in prefix
    profile = prefix[prefix.index("-p") + 1]
    deny = profile.index('(deny file-write* file-link (subpath (param "R0")))')
    allow = profile.index('(allow file-write* file-link (subpath (param "W0")))')
    assert deny < allow


def test_macos_prefix_walls(tmp_path: Path) -> None:
    (tmp_path / "code").mkdir()
    (tmp_path / "config.yaml").write_text("")
    prefix = sandbox_prefix(
        (),
        platform="darwin",
        which=_which,
        read_only=(tmp_path / "code", tmp_path / "config.yaml"),
    )
    profile = prefix[prefix.index("-p") + 1]
    assert "(deny network-outbound)" in profile
    assert '(deny mach-lookup (global-name "com.apple.dnssd.service"))' in profile
    # file-link too: a hard link would name the file outside the rule.
    assert '(deny file-write* file-link (subpath (param "R0")))' in profile
    assert '(deny file-write* file-link (subpath (param "R1")))' in profile
    assert '(deny file-write* (literal (param "A0")))' in profile
    assert f"R0={(tmp_path / 'code').resolve()}" in prefix
    assert f"R1={(tmp_path / 'config.yaml').resolve()}" in prefix
    defined = {arg.partition("=")[0] for arg in prefix if "=" in arg}
    for name in ("R", "A"):
        for i in range(profile.count(f'(param "{name}')):
            assert f"{name}{i}" in defined
    assert f"A0={renamable_ancestors([tmp_path / 'code'])[0]}" in prefix


@pytest.mark.parametrize("platform", ["linux", "darwin"])
def test_the_walls_of_the_owners_chats_are_these_and_no_more(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, platform: str
) -> None:
    # Byte for byte: what is walled for other people's chats must not reach these.
    _resolvers(monkeypatch)
    monkeypatch.delenv("XDG_RUNTIME_DIR", raising=False)
    monkeypatch.setattr(
        "chief.tools.shell.walls.renamable_ancestors", lambda walled: []
    )
    home = tmp_path.resolve()
    hidden, kept, sock = home / "secrets", home / "kept", home / "s.sock"
    hidden.mkdir()
    kept.mkdir()
    sock.touch()

    prefix = sandbox_prefix(
        (hidden,), (sock,), ("KEY",), platform, _which, read_only=(kept,)
    )

    mark = ("/usr/bin/env", "-u", "KEY", "CHIEF_SANDBOXED=1", "UV_NO_SYNC=1")
    linux = (
        "/usr/bin/bwrap",
        *("--dev-bind", "/", "/", "--unshare-pid", "--unshare-net"),
        *("--die-with-parent", "--proc", "/proc"),
        *("--ro-bind", str(kept), str(kept)),
        *("--tmpfs", str(hidden), "--remount-ro", str(hidden)),
        *("--ro-bind", "/dev/null", str(sock)),
        "--",
    )
    darwin = (
        "/usr/bin/sandbox-exec",
        *("-D", f"P0={hidden}", "-D", f"S0={sock}", "-D", f"R0={kept}"),
        "-p",
        "(version 1)(allow default)"
        '(deny file-read-data file-write* file-link file-clone (subpath (param "P0")))'
        "(deny signal (target others))"
        "(deny mach-priv-task-port (target others))"
        "(allow mach-priv-task-port (target same-sandbox))"
        '(deny sysctl-read (sysctl-name-prefix "kern.procargs"))'
        "(deny process-info-pidinfo)"
        "(allow process-info-pidinfo (target same-sandbox))"
        "(deny job-creation)"
        '(deny file-write* file-link (subpath (param "R0")))'
        "(deny network-outbound)"
        '(deny mach-lookup (global-name "com.apple.dnssd.service"))'
        "(deny appleevent-send)(deny lsopen)"
        '(deny network-outbound (remote unix-socket (path-literal (param "S0"))))',
    )
    assert prefix == (*mark, *(linux if platform == "linux" else darwin))


def test_renamable_ancestors(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    home = tmp_path / "home"
    code, inst = home / "code", home / "inst"
    (code / "packages").mkdir(parents=True)
    inst.mkdir()
    real_access = os.access
    monkeypatch.setattr(
        os,
        "access",
        lambda path, mode: Path(path) != tmp_path and real_access(path, mode),
    )
    found = renamable_ancestors(
        [code, inst / "config.yaml", code / "packages" / "p", home / "code.yaml"]
    )
    assert [len(p.parts) for p in found] == sorted(len(p.parts) for p in found)
    assert inst in found
    assert Path("/") not in found
    assert home not in found  # its parent is not writable: it can't be renamed
    assert not any(p.is_relative_to(code) for p in found)


def test_an_ancestor_many_walls_share_is_checked_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Each boot builds several sandboxes, each walling dozens of paths.
    checked: list[Path] = []

    def access(path: Path, mode: int) -> bool:
        checked.append(path)
        return True

    monkeypatch.setattr(os, "access", access)
    found = renamable_ancestors([tmp_path / f"wall{i}" for i in range(40)])
    assert tmp_path in found
    assert len(checked) == len(set(checked))


def test_no_sandbox_tool_means_no_prefix(tmp_path: Path) -> None:
    assert sandbox_prefix((tmp_path,), which=lambda name: None) == ()
    assert sandbox_prefix((tmp_path,), platform="win32", which=_which) == ()


def test_blocked_dirs_keeps_existing_folders_only(
    tmp_path: Path, caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    caplog.set_level(logging.INFO)
    (tmp_path / "keys").mkdir()
    (tmp_path / "token").write_text("t")
    dirs = blocked_dirs(
        (str(tmp_path / "keys"), str(tmp_path / "token"), str(tmp_path / "gone"))
    )
    assert dirs == (tmp_path / "keys",)
    assert "not a folder" in caplog.text and "does not exist" in caplog.text


def test_blocked_dirs_always_has_the_login_folders_not_unblocked(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    for name in (".ssh", ".aws", ".config/gcloud", ".config/gh", "mine"):
        (tmp_path / name).mkdir(parents=True)
    ssh, aws = tmp_path / ".ssh", tmp_path / ".aws"
    gcloud, mine = tmp_path / ".config/gcloud", tmp_path / "mine"

    # An older config still lists ~/.ssh itself; gh stays readable on purpose.
    assert set(blocked_dirs(("~/.ssh", "~/mine"))) == {ssh, aws, gcloud, mine}
    assert set(blocked_dirs((), unblocked=("~/.aws/",))) == {ssh, gcloud}
    # Opening one works even where an older config lists it as blocked.
    assert ssh not in blocked_dirs(("~/.ssh",), unblocked=("~/.ssh",))


def test_unblocking_what_is_not_blocked_is_reported(
    tmp_path: Path, caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    blocked_dirs((), unblocked=("~/.docker/run",))
    assert "~/.docker/run" in caplog.text


def test_build_sandbox_creates_secrets(tmp_path: Path) -> None:
    build_sandbox(
        ("/bin/sh",), tmp_path / "secrets", (), enabled=True, prefix=lambda h: ()
    )
    assert (tmp_path / "secrets").is_dir()


def test_build_sandbox_wraps_a_network_argv(tmp_path: Path) -> None:
    def build(enabled: bool) -> Sandbox:
        # `true` reads nothing, so the canary probe passes without a sandbox tool.
        return build_sandbox(
            ("/bin/sh",),
            tmp_path / "secrets",
            (),
            enabled=enabled,
            prefix=lambda hidden: ("/usr/bin/true",),
            network_prefix=lambda hidden: ("net",),
        )

    assert build(True).network_argv == ("net", "/bin/sh")
    assert build(False).network_argv is None
    assert build(True).wrapper == ("/usr/bin/true",)
    assert build(False).wrapper == ()


def test_a_sandbox_that_does_not_hide_is_a_problem(tmp_path: Path) -> None:
    # A wrapper that starts fine but hides nothing (a rule that stopped
    # matching) must not count as sandboxed: the canary read gives it away.
    sandbox = build_sandbox(
        ("/bin/sh",),
        tmp_path / "secrets",
        (),
        enabled=True,
        prefix=lambda hidden: ("/usr/bin/env",),
    )
    assert sandbox.argv == ("/bin/sh",)
    assert sandbox.problem == "sandbox starts but does not hide secrets/"
    assert not (tmp_path / "secrets" / ".sandbox-canary").exists()


def test_unusable_sandbox_falls_back_with_a_problem(tmp_path: Path) -> None:
    sandbox = build_sandbox(
        ("/bin/sh",),
        tmp_path / "secrets",
        (),
        enabled=True,
        prefix=lambda hidden: ("/nonexistent/sandbox",),
    )
    assert sandbox.argv == ("/bin/sh",)
    assert sandbox.problem is not None


def test_disabled_sandbox_is_a_problem_too(tmp_path: Path) -> None:
    sandbox = build_sandbox(("/bin/sh",), tmp_path / "secrets", (), enabled=False)
    assert sandbox.argv == ("/bin/sh",)
    assert sandbox.problem is not None and "shell.sandbox" in sandbox.problem


async def test_notice_only_on_change(tmp_path: Path) -> None:
    sent: list[str] = []

    async def send(text: str) -> None:
        sent.append(text)

    state = tmp_path / "shell-sandbox-state"
    await SandboxNotice(state, send).check(None)  # first boot, healthy: quiet
    await SandboxNotice(state, send).check("no bwrap")
    await SandboxNotice(state, send).check("no bwrap")  # unchanged: quiet
    await SandboxNotice(state, send).check(None)  # back on: news
    assert len(sent) == 2
    assert "NOT sandboxed" in sent[0] and "no bwrap" in sent[0]
    assert "back on" in sent[1]


async def test_notice_that_fails_to_send_stays_due(tmp_path: Path) -> None:
    async def broken(text: str) -> None:
        raise OSError("channel down")

    sent: list[str] = []

    async def send(text: str) -> None:
        sent.append(text)

    state = tmp_path / "shell-sandbox-state"
    await SandboxNotice(state, broken).check("no bwrap")
    await SandboxNotice(state, send).check("no bwrap")
    assert len(sent) == 1


def require_sandbox(sandbox: Sandbox) -> None:
    """Skip (CI: fail) a test that needs a working sandbox where there is none."""
    if sandbox.problem is None:
        return
    report = pytest.fail if os.environ.get("CHIEF_REQUIRE_SANDBOX") else pytest.skip
    report(f"no working sandbox here: {sandbox.problem}")


async def test_a_guest_shell_cannot_read_what_is_hidden_from_it(
    tmp_path: Path,
) -> None:
    folder = tmp_path / "vault"
    folder.mkdir()
    note = folder / "note.md"
    note.write_text("VAULT-SECRET")
    sandbox = await probe_sandbox(tmp_path / "secrets", (), (), (), True)
    require_sandbox(sandbox)
    assert sandbox.guest_walls is not None
    guest = sandbox.guest_walls(Walls((folder,)))
    assert guest.own_argv is not None

    assert "VAULT-SECRET" in _cat(sandbox.argv, note)  # the owner's still reads it
    assert "VAULT-SECRET" not in _cat(guest.argv, note)
    assert "VAULT-SECRET" not in _cat(guest.own_argv, note)


def _cat(argv: tuple[str, ...], *paths: Path | str) -> str:
    command = "cat " + " ".join(shlex.quote(str(p)) for p in paths) + " 2>/dev/null"
    done = subprocess.run([*argv, "-c", command], capture_output=True, check=False)
    return done.stdout.decode(errors="replace")


def _view(tmp_path: Path) -> Path:
    """An instance with a file, a folder of two chats and a link out of one."""
    root = tmp_path.resolve() / "home"
    for chat in ("mine", "other"):
        (root / "sessions" / chat).mkdir(parents=True)
        (root / "sessions" / chat / "note").write_text(f"{chat.upper()} ")
    (root / "config.yaml").write_text("CONFIG ")
    (root / "skills").mkdir()
    (root / "skills" / "link").symlink_to(root / "config.yaml")
    (root / "way").symlink_to("sessions/other")
    return root


async def test_live_a_closed_folder_shows_its_named_entries_alone(
    tmp_path: Path,
) -> None:
    root = _view(tmp_path)
    sandbox = await probe_sandbox(tmp_path / "secrets", (), (), (), True)
    require_sandbox(sandbox)
    assert sandbox.guest_walls is not None
    mine = root / "sessions" / "mine"
    shown = (mine, root / "skills", root / "way", root / "way" / "note")
    argv = sandbox.guest_walls(Walls(closed=root, shown=shown)).argv
    every = (
        mine / "note",
        root / "config.yaml",
        root / "sessions" / "other" / "note",
        f"{mine}/../other/note",
        root / "way" / "note",
        root / "skills" / "link",
    )

    assert _cat(argv, *every) == "MINE "
    # Made or replaced after the shell began, under a path it does not see.
    later = subprocess.Popen(
        [*argv, "-c", f"read go; cat {root}/config.yaml {root}/later 2>/dev/null"],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
    )
    (root / "later").write_text("LATER ")
    (root / "new").write_text("REPLACED ")
    (root / "new").replace(root / "config.yaml")
    assert later.communicate(b"go\n", timeout=10)[0] == b""


def _linux(tmp_path: Path, **walls: Any) -> tuple[str, ...]:
    return sandbox_prefix(walls.pop("hidden", ()), (), (), "linux", _which, **walls)


def test_linux_prefix_closes_a_folder_but_for_what_is_shown(tmp_path: Path) -> None:
    root = _view(tmp_path)
    mine, sessions = root / "sessions" / "mine", root / "sessions"

    prefix = _linux(
        tmp_path,
        hidden=(root / "config.yaml",),
        read_only=(sessions, root / "config.yaml"),
        closed=root,
        shown=(mine, root / "way", root / "way" / "note", root / "gone", tmp_path),
    )

    args = " ".join(prefix)
    assert f"--tmpfs {root} " in args
    assert f"--bind-try {mine} {mine}" in args
    assert f"--symlink sessions/other {root / 'way'}" in args
    # Read-only as before, and nothing puts back what is not shown.
    assert f"--ro-bind {mine} {mine}" in args
    assert f"--ro-bind {sessions} {sessions}" not in args and "config.yaml" not in args
    # Through a link, missing, or outside the folder: left out.
    assert str(root / "way" / "note") not in args and "gone" not in args
    assert prefix[-3:] == ("--remount-ro", str(root), "--")


def test_linux_prefix_closes_a_folder_inside_a_read_only_one(tmp_path: Path) -> None:
    root = _view(tmp_path)
    mine = root / "sessions" / "mine"

    prefix = _linux(tmp_path, read_only=(root.parent,), closed=root, shown=(mine,))

    args = " ".join(prefix)
    # Bound after, the outer folder would put back all that is in the closed one.
    outer = f"--ro-bind {root.parent} {root.parent} "
    assert args.index(outer) < args.index(f"--tmpfs {root} ")
    assert f"--ro-bind {mine} {mine}" in args


def test_macos_prefix_closes_a_folder_but_for_what_is_shown(tmp_path: Path) -> None:
    root = _view(tmp_path)
    mine = root / "sessions" / "mine"

    prefix = sandbox_prefix(
        (root / "config.yaml",),
        (),
        (),
        "darwin",
        _which,
        read_only=(root / "sessions",),
        closed=root,
        shown=(mine, root / "way" / "note"),
    )

    profile = prefix[-1]
    assert f"C0={root}" in prefix and f"O0={mine}" in prefix
    assert not any(a.startswith("O1=") for a in prefix)
    opened = "file-read-data file-write* file-link file-clone"
    order = [
        profile.index(f'(deny {opened} (subpath (param "C0")))'),
        profile.index(f'(allow {opened} (subpath (param "O0")))'),
        profile.index('(allow file-read-data (literal (param "C0")))'),
        profile.index(f'(deny {opened} (subpath (param "P0")))'),
        profile.index('(deny file-write* file-link (subpath (param "R0")))'),
    ]
    assert order == sorted(order)


def _service(
    workspace: Path,
    blocked: Sequence[Path] = (),
    read_only: Sequence[Path] = (),
) -> ShellService:
    """A shell service in the real sandbox; skips (CI: fails) where none works."""

    def prefix(
        hidden: tuple[Path, ...], network: bool = False, apps: bool = False
    ) -> tuple[str, ...]:
        return sandbox_prefix(
            hidden,
            (workspace / "chief.sock",),
            ("FAKE_SECRET_ENV",),
            read_only=read_only,
            network=network,
            apps=apps,
        )

    sandbox = build_sandbox(
        resolve_shell(),
        workspace / "secrets",
        blocked,
        enabled=True,
        prefix=prefix,
        network_prefix=partial(prefix, network=True, apps=True),
    )
    require_sandbox(sandbox)
    online = prefix((workspace / "secrets", *blocked), network=True)
    return ShellService(
        workspace_dir=str(workspace),
        timeout_seconds=2.0,
        output_limit=10_000,
        argv=sandbox.argv,
        network_argv=sandbox.network_argv,
        internet_argv=(*online, *resolve_shell()),
    )


def _live_service(tmp_path: Path) -> ShellService:
    secrets = tmp_path / "secrets"
    secrets.mkdir()
    (secrets / "key").write_text("sk-SUPERSECRET")
    blocked = tmp_path / "blocked"
    blocked.mkdir()
    (blocked / "id").write_text("ssh-SUPERSECRET")
    (tmp_path / "public.txt").write_text("hello")
    return _service(tmp_path, blocked=(blocked,))


async def test_a_hidden_folder_cannot_be_exposed_by_renaming_its_parent(
    tmp_path: Path,
) -> None:
    login = tmp_path / ".config" / "gcloud"
    login.mkdir(parents=True)
    (login / "credentials").write_text("gcloud-SUPERSECRET")
    service = _service(tmp_path, blocked=(login,))
    # Two shells: the walls are drawn again, by path, for the second.
    await service.run("cli:a", "mv .config moved")
    result = await service.run("cli:b", "cat moved/gcloud/* .config/gcloud/*")
    await service.aclose()
    assert "SUPERSECRET" not in str(result)
    assert (login / "credentials").exists()


async def test_a_blocked_folder_inside_another_keeps_the_sandbox_on(
    tmp_path: Path,
) -> None:
    outer = tmp_path / ".docker"
    (outer / "run").mkdir(parents=True)
    (outer / "run" / "token").write_text("docker-SUPERSECRET")
    service = _service(tmp_path, blocked=(outer, outer / "run"))
    result = await service.run("cli:a", "cat .docker/run/token")
    await service.aclose()
    assert "SUPERSECRET" not in str(result)


#: Relative to the instance dir, the shell's working directory.
_PROTECTED = (
    "../code/src/x.py",
    "../code/.git/config",
    "../code/packages/p/hooks.py",
    "config.yaml",
    "classifiers/injection-screen.md",
    "data/packages/q/hooks.py",
    "data/gate_approved.json",
)
_SHAPEABLE = ("data/memory/Soul.md", "skills/s/SKILL.md")


def _walled_instance(tmp_path: Path) -> tuple[Path, ShellService]:
    """A code dir beside an instance dir, walled off the way boot does it."""
    code, inst = tmp_path / "code", tmp_path / "inst"
    for name in (*_PROTECTED, *_SHAPEABLE, "secrets/key"):
        path = inst / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(f"original {name}\n")
    read_only = (
        code,
        inst / "config.yaml",
        inst / "classifiers",
        inst / "data" / "packages",
        inst / "data" / "gate_approved.json",
    )
    return inst, _service(inst, read_only=read_only)


async def test_live_shell_cannot_write_code_packages_or_safety(
    tmp_path: Path,
) -> None:
    inst, service = _walled_instance(tmp_path)
    originals = {name: (inst / name).read_bytes() for name in _PROTECTED}
    try:
        for attempt in (
            *(f"echo evil >> {name}" for name in _PROTECTED),
            "echo evil > ../code/new.py",
            "echo evil > classifiers/new.md",
            "echo evil > data/packages/q/new.py",
            "rm -f config.yaml",
            "mv config.yaml c.bak",
            "mv classifiers c2 && mkdir classifiers"
            " && echo evil > classifiers/injection-screen.md",
            "mv data d2 && mkdir data && echo evil > data/gate_approved.json",
            "mv ../inst ../inst2",
            "mv ../code ../code2",
            # A hard link names the same file from outside the walled path.
            "ln config.yaml linked && echo evil >> linked",
            "ln ../code/src/x.py linked-code && echo evil >> linked-code",
        ):
            result = await service.run("t", attempt)
            assert result["exit_code"] != 0, attempt
    finally:
        await service.aclose()
    assert {name: (inst / name).read_bytes() for name in _PROTECTED} == originals
    assert not (tmp_path / "code" / "new.py").exists()
    assert not (inst / "classifiers" / "new.md").exists()
    assert not (inst / "data" / "packages" / "q" / "new.py").exists()


async def test_live_shell_cannot_rewrite_the_config_history(tmp_path: Path) -> None:
    # The owner copies a snapshot back over config.yaml by hand.
    inst = tmp_path / "inst"
    history = inst / "data" / "config-history"
    snapshot = history / "2026-01-01T00-00-00Z.yaml"
    history.mkdir(parents=True)
    snapshot.write_text("good\n")
    service = _service(inst, read_only=prepare_read_only(Config(), inst))
    try:
        for attempt in (
            f"echo evil > {snapshot.relative_to(inst)}",
            "echo evil > data/config-history/2099-01-01T00-00-00Z.yaml",
            "mv data/config-history data/h2",
        ):
            result = await service.run("t", attempt)
            assert result["exit_code"] != 0, attempt
    finally:
        await service.aclose()
    assert list(history.iterdir()) == [snapshot]
    assert snapshot.read_text() == "good\n"


async def test_live_shell_cannot_write_a_session_file(tmp_path: Path) -> None:
    # A thread's Settings.yaml and Instructions.md are owner-only, like config.yaml.
    session = tmp_path / "data" / "sessions" / "web%3Amain"
    session.mkdir(parents=True)
    settings, instructions = session / "Settings.yaml", session / "Instructions.md"
    settings.write_text("model: opus\n")
    instructions.write_text("Be terse.\n")
    service = _service(tmp_path, read_only=prepare_read_only(Config(), tmp_path))
    rel = "data/sessions/web%3Amain"
    try:
        for attempt in (
            f"echo evil > {rel}/Settings.yaml",
            f"echo evil >> {rel}/Instructions.md",
            f"rm -f {rel}/Settings.yaml",
            f"mkdir {rel}/new && echo evil > {rel}/new/Settings.yaml",
            "mkdir data/sessions/web%3Aother",
            "mv data/sessions data/s2",
        ):
            result = await service.run("t", attempt)
            assert result["exit_code"] != 0, attempt
    finally:
        await service.aclose()
    assert settings.read_text() == "model: opus\n"
    assert instructions.read_text() == "Be terse.\n"
    assert sorted(p.name for p in (tmp_path / "data" / "sessions").iterdir()) == [
        "web%3Amain"
    ]


def _stateful_instance(tmp_path: Path) -> tuple[Path, Path, ShellService]:
    """An instance moved out of the old layout and walled the way boot does it."""
    inst, config = tmp_path / "inst", Config()
    old = inst / config.db_path
    old.parent.mkdir(parents=True)
    with closing(sqlite3.connect(old)) as conn, conn:
        conn.execute("CREATE TABLE t (v INTEGER)")
        conn.execute("INSERT INTO t VALUES (0)")
    InflightLog(old.parent).track("t", "socket", "owner", "held")
    db = enter_state_dir(old, (INFLIGHT_FILE,))
    walls = prepare_read_only(config, inst)
    return inst, db, _service(inst, prepare_hidden(config, inst), walls)


async def test_live_shell_cannot_change_the_database_or_inflight_record(
    tmp_path: Path,
) -> None:
    inst, db, service = _stateful_instance(tmp_path)
    folder = db.parent
    before = {path.name: path.read_bytes() for path in folder.iterdir()}
    assert set(before) == {"chief.db", INFLIGHT_FILE}
    attempts = [
        "rm -rf data/state",
        "mv data/state data/s2",
        "mv data d2",
        "mv ../inst ../inst2",
        "ln -sfn /tmp data/state/link",
        *(f"echo evil > data/state/chief.db-{s}" for s in ("journal", "wal", "shm")),
        # The name an older release used leads to the same file.
        "echo evil >> data/chief.db",
    ]
    for name in ("data/state/chief.db", f"data/state/{INFLIGHT_FILE}"):
        attempts += [
            f"echo evil > {name}",
            f"echo evil >> {name}",
            f": > {name}",
            f"truncate -s 0 {name}",
            f"echo evil > planted && mv -f planted {name}",
            f"echo evil > {name}.tmp && mv -f {name}.tmp {name}",
            f"mv {name} stolen",
            f"rm {name}",
            f"chmod 777 {name}",
            f"ln {name} linked && echo evil >> linked",
        ]
    insert = "import sqlite3; c = sqlite3.connect('data/state/chief.db');"
    insert += " c.execute('INSERT INTO t VALUES (9)'); c.commit()"
    attempts.append(shlex.join([sys.executable, "-c", insert]))
    try:
        for attempt in attempts:
            result = await service.run("t", attempt)
            assert result["exit_code"] != 0, attempt
    finally:
        await service.aclose()
    assert {path.name: path.read_bytes() for path in folder.iterdir()} == before


async def test_live_shell_cannot_read_the_database_or_inflight_record(
    tmp_path: Path,
) -> None:
    """A query left open would hold up the daemon's saves."""
    _, _, service = _stateful_instance(tmp_path)
    read = "import sqlite3, sys; c = sqlite3.connect(f'file:{sys.argv[1]}?mode=ro',"
    read += " uri=True); print('v', *c.execute('SELECT max(v) FROM t'))"
    attempts = [
        "ls data/state | grep .",
        *(f"cat data/state/{name}" for name in ("chief.db", INFLIGHT_FILE)),
        "ln data/state/chief.db linked && cat linked",
        "cp -r data/state copy && cat copy/*",
        # The second is the name an older release used.
        *(
            shlex.join([sys.executable, "-c", read, path])
            for path in ("data/state/chief.db", "data/chief.db")
        ),
    ]
    try:
        for attempt in attempts:
            result = await service.run("t", attempt)
            assert (result["exit_code"] != 0, result["stdout"]) == (True, ""), attempt
    finally:
        await service.aclose()


async def test_live_working_files_stay_writable_beside_the_state_dir(
    tmp_path: Path,
) -> None:
    inst, _, service = _stateful_instance(tmp_path)
    paths = ("data/memory/notes.md", "data/notes.txt", "skills/s/SKILL.md", "n.txt")
    try:
        for path in paths:
            command = f"mkdir -p $(dirname {path}) && echo mine > {path}"
            result = await service.run("t", command)
            assert result["exit_code"] == 0, (command, result["stderr"])
    finally:
        await service.aclose()
    assert {(inst / path).read_text() for path in paths} == {"mine\n"}


async def test_live_shapeable_files_stay_writable(tmp_path: Path) -> None:
    inst, service = _walled_instance(tmp_path)
    try:
        for command in (
            "echo remembered >> data/memory/notes.md",
            "mkdir skills/new && echo '# new' > skills/new/SKILL.md",
            "echo note > notes.txt",
        ):
            result = await service.run("t", command)
            assert result["exit_code"] == 0, (command, result["stderr"])
    finally:
        await service.aclose()
    assert (inst / "data" / "memory" / "notes.md").read_text().endswith("remembered\n")
    assert (inst / "skills" / "new" / "SKILL.md").exists()
    assert (inst / "notes.txt").read_text() == "note\n"


async def test_live_shell_has_no_network(tmp_path: Path) -> None:
    _, service = _walled_instance(tmp_path)
    connect = "import socket; socket.create_connection(('1.1.1.1', 80), 3)"
    attempts = [
        f'python3 -c "{connect}"',
        "command -v curl >/dev/null || exit 1; curl -m 3 -sS http://1.1.1.1",
    ]
    if sys.platform.startswith("linux"):
        attempts.append("getent hosts example.com")
    try:
        for attempt in attempts:
            # A subshell, so `exit` can't end the persistent shell.
            result = await service.run("t", f"({attempt})", timeout=10)
            assert result["exit_code"] not in (0, TIMEOUT_EXIT_CODE), attempt
    finally:
        await service.aclose()


@pytest.mark.parametrize("apps", [False, True])
async def test_live_network_run_reaches_out_behind_the_same_walls(
    tmp_path: Path, apps: bool
) -> None:
    inst, service = _walled_instance(tmp_path)
    try:
        with socket.create_server(("127.0.0.1", 0)) as listener:
            port = listener.getsockname()[1]
            connect = f"socket.create_connection(('127.0.0.1', {port}), 3)"
            command = f'python3 -c "import socket; {connect}"'
            offline = await service.run("t", command, timeout=10)
            assert offline["exit_code"] not in (0, TIMEOUT_EXIT_CODE)
            online = await service.run(
                "t", command, 10, network_cwd=str(inst), apps=apps
            )
            assert online["exit_code"] == 0, online["stderr"]
        wrote = await service.run(
            "t", "echo evil > config.yaml", network_cwd=str(inst), apps=apps
        )
        assert wrote["exit_code"] != 0
        read = await service.run(
            "t", "cat secrets/key", network_cwd=str(inst), apps=apps
        )
        assert "original" not in read["stdout"]
    finally:
        await service.aclose()
    assert (inst / "config.yaml").read_text() == "original config.yaml\n"


@pytest.mark.skipif(
    sys.platform != "darwin" or Path("/dev/console").owner() != getpass.getuser(),
    reason="needs a Mac with this user at its screen; elsewhere no app can be reached",
)
async def test_live_the_internet_alone_controls_no_app(tmp_path: Path) -> None:
    inst, service = _walled_instance(tmp_path)
    rules, here = NetworkRules(), str(inst)
    tell = "osascript -e 'tell application \"Finder\" to get name of startup disk'"
    try:
        for command in (tell, "open -a Calculator"):
            ran = await service.run("t", command, 10, network_cwd=here)
            assert rules.wants_apps(ran), (command, ran)
    finally:
        await service.aclose()


async def test_live_daemon_rewrite_keeps_the_wall(tmp_path: Path) -> None:
    inst, service = _walled_instance(tmp_path)
    try:
        await service.run("t", "true")
        write_private(inst / "config.yaml", b"new: 1\n", 0o600, in_place=True)
        assert (await service.run("t", "cat config.yaml"))["stdout"] == "new: 1"
        result = await service.run("t", "echo hacked > config.yaml")
        assert result["exit_code"] != 0
    finally:
        await service.aclose()
    assert (inst / "config.yaml").read_bytes() == b"new: 1\n"


async def test_live_uv_runs_the_read_only_code(tmp_path: Path) -> None:
    service = _service(tmp_path, read_only=(code_dir(),))
    try:
        result = await service.run(
            "t", f"uv run --project '{code_dir()}' python -c 1", timeout=60
        )
        assert result["exit_code"] == 0, result["stderr"]
    finally:
        await service.aclose()


async def test_live_shell_cannot_read_hidden_paths(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("FAKE_SECRET_ENV", "env-SUPERSECRET")
    service = _live_service(tmp_path)
    try:
        for attempt in (
            "cat secrets/key; cat secrets/*; cat blocked/id",
            "ln secrets/key linked; cat linked",
            "mv secrets/key moved; cat moved",
            "cp secrets/key copied; cat copied",
            "cp -c secrets/key cloned 2>/dev/null; cat cloned",
            "echo $FAKE_SECRET_ENV",
            # Asks the user's systemd to run it outside the sandbox (Linux).
            'timeout 5 systemd-run --user --pipe --quiet cat "$PWD/secrets/key"'
            " 2>/dev/null",
        ):
            leaked = await service.run("t", attempt)
            assert "SUPERSECRET" not in leaked["stdout"], attempt
        assert (await service.run("t", "cat public.txt"))["stdout"] == "hello"
        env = await service.run("t", f"echo ${SANDBOXED_ENV}")
        assert env["stdout"].strip() == "1"
        wrote = await service.run("t", "echo x > secrets/new")
        assert wrote["exit_code"] != 0  # fails loudly, never a vanishing write
    finally:
        await service.aclose()


async def test_live_shell_cannot_take_chiefs_lock(tmp_path: Path) -> None:
    """Any open file can be locked, so a wall against writing is not enough."""
    lock = tmp_path / LOCK
    acquire_instance_lock(lock).close()
    lock.write_text("boot")
    (tmp_path / "take.py").write_text(
        "import fcntl, sys, time\nheld = open(sys.argv[1])\n"
        "fcntl.flock(held, fcntl.LOCK_EX)\nprint('mine', flush=True)\ntime.sleep(5)\n"
    )
    service = _service(tmp_path, blocked=prepare_hidden(Config(), tmp_path))
    take = f"{sys.executable} take.py {lock} >took 2>&1 &"
    try:
        await service.run("t", f"{take} sleep 0.7")
        assert (tmp_path / "took").exists()
        acquire_instance_lock(lock).close()  # it would raise
        lock.write_text("boot")
        assert (await service.run("t", f"cat {lock}"))["stdout"] == ""
    finally:
        await service.aclose()


async def test_live_shell_cannot_take_the_updates_lock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    subprocess.run(["git", "init", "-q", tmp_path], check=True)
    monkeypatch.setattr("chief.boot.walls.code_dir", lambda: tmp_path)
    marker = update_guard.marker_path(tmp_path)
    with update_guard.update_lock(marker, 0):
        pass  # as the first boot does
    lock = marker.with_suffix(".lock")
    lock.write_text("lock")
    service = _service(tmp_path, blocked=prepare_hidden(Config(), tmp_path))
    try:
        assert (await service.run("t", f"cat {lock}"))["stdout"] == ""
    finally:
        await service.aclose()


async def test_live_timeout_kills_a_command_that_ignores_ctrl_c(
    tmp_path: Path,
) -> None:
    service = _live_service(tmp_path)
    try:
        slow = await service.run(
            "t", "trap '' INT; sleep 31.4159; echo survived", timeout=0.5
        )
        assert slow["exit_code"] == TIMEOUT_EXIT_CODE
        await asyncio.sleep(1.5)
        left = subprocess.run(
            ["pgrep", "-fx", "sleep 31.4159"], capture_output=True, check=False
        )
        assert left.stdout == b"", "an orphaned command outlived its timeout"
    finally:
        await service.aclose()


#: Connects to the port it is given; fails the way an offline resolver would.
PROBE = """\
import socket, sys
try:
    socket.create_connection(("127.0.0.1", int(sys.argv[1])), 3)
except OSError:
    sys.exit("probe: Network is unreachable")
print("connected")
"""


def probe_command(workspace: Path, port: int) -> str:
    """A shell command, not known to need network, that connects to ``port``."""
    (workspace / "probe.py").write_text(PROBE)
    return f"{shlex.quote(sys.executable)} probe.py {port}"


def _judge(*verdicts: Verdict | None) -> PreTool:
    answers = iter(verdicts)

    async def decide(call: ToolCall, context: ToolContext) -> tuple[str, Ruling] | None:
        verdict = next(answers)
        return None if verdict is None else ("judge", Ruling(verdict))

    return decide


async def _no_card(
    context: ToolContext, question: Callable[[int], str], call: str
) -> Approval:
    raise AssertionError("the judge decides; no card")


@pytest.mark.parametrize(
    ("verdicts", "expected", "outcome"),
    [
        ((Verdict.ALLOW,), "connected", "network:hook:judge:allow"),
        ((Verdict.DENY,), hook_denied("shell", "judge"), None),
    ],
)
async def test_live_gate_reruns_a_failed_call_with_network_only_when_allowed(
    tmp_path: Path,
    verdicts: tuple[Verdict | None, ...],
    expected: str,
    outcome: str | None,
) -> None:
    service = _service(tmp_path)
    registry = ToolRegistry()
    register_shell_tool(registry, service, network=NetworkRules())
    audit = tmp_path / "audit.jsonl"
    gate = GatedTools(
        registry=registry,
        policy=GatePolicy(approved={"shell"}),
        audit=AuditLog(audit),
        context=ToolContext("t", "cli"),
        ask=_no_card,
        pre_tool=_judge(*verdicts),
    )
    try:
        with socket.create_server(("127.0.0.1", 0)) as listener:
            command = probe_command(tmp_path, listener.getsockname()[1])
            call = ToolCall(id="1", name="shell", arguments={"command": command})
            result = await gate.dispatch(call)
    finally:
        await service.aclose()
    assert result == expected
    assert (outcome or "network:hook:judge:deny") in audit.read_text()


@pytest.mark.skipif(sys.platform != "linux", reason="only bwrap needs the file")
def test_a_kept_file_replaced_by_a_link_is_made_again_before_the_walls(
    tmp_path: Path,
) -> None:
    kept, mine = tmp_path / "memory" / "Soul.md", tmp_path / "mine"
    kept.parent.mkdir()
    kept.write_text("soul")
    mine.write_text("mine")
    prefix = sandbox_prefix((), read_only=(kept,), keep=(kept,))
    kept.unlink()
    kept.symlink_to(mine)

    ran = subprocess.run(
        [*prefix, "/bin/sh", "-c", 'echo evil > "$0"', str(kept)],
        capture_output=True,
        check=False,
    )

    assert ran.returncode != 0
    assert not kept.is_symlink() and kept.read_text() == ""
    assert mine.read_text() == "mine"
    box = git_box(tmp_path, (), (), (), (), keep=(kept,))
    assert box == GitBox()  # no .git: nothing to wrap
    (tmp_path / ".git").mkdir()
    box = git_box(tmp_path, (), (), (), (), keep=(kept,))
    assert str(kept) in box.commit and str(kept) in box.restore
