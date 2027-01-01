"""The host shell tool: per-thread persistent shells spawned by the daemon.

Drives real shell subprocesses through :class:`ShellService` the way the agent loop
does — via ``ShellService.run`` and the registered ``shell`` tool — covering the
semantics ported from the old sandbox: thread isolation, state persistence,
timeout-with-kill, output cap, syntax pre-check, and shell-death reporting.
"""

import asyncio
import shutil
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any

import pytest

from chief.handover import JOB_ENVS
from chief.permissions import ReadsAll
from chief.provider.base import ToolCall
from chief.tools import NeedsNetwork, ToolContext, ToolRegistry
from chief.tools.files import register_file_tools
from chief.tools.shell.host import (
    SHELL_DIED_EXIT_CODE,
    SYNTAX_ERROR_EXIT_CODE,
    TIMEOUT_EXIT_CODE,
    ShellHost,
    resolve_shell,
)
from chief.tools.shell.network import NetworkRules
from chief.tools.shell.prompt import host_label, shell_prompt_line
from chief.tools.shell.sandbox import Sandbox
from chief.tools.shell.service import (
    ShellKey,
    ShellService,
    _format_shell_result,
    register_shell_tool,
)
from chief.tools.shell.walls import Walls


@pytest.fixture
def shell(tmp_path: Path) -> ShellService:
    """A ShellService rooted at tmp_path with tight limits (fast tests)."""
    return ShellService(
        workspace_dir=str(tmp_path / "ws"), timeout_seconds=2.0, output_limit=10_000
    )


def _call(command: str) -> ToolCall:
    return ToolCall(id="1", name="shell", arguments={"command": command})


# ---- result formatting ----------------------------------------------------------


def test_format_result_marks_what_went_wrong() -> None:
    result = {"stdout": "", "stderr": "boom", "exit_code": 2, "truncated": True}
    text = _format_shell_result(result)
    assert "boom" in text and "exit code 2" in text and "truncated" in text
    assert _format_shell_result({}) == "(no output)"


# ---- resolve_shell -------------------------------------------------------------


@pytest.mark.parametrize(
    ("name", "flags"), [("bash", ("--norc", "--noprofile")), ("zsh", ("-f",))]
)
def test_resolve_shell_picks_flags_that_skip_startup_files(
    monkeypatch: pytest.MonkeyPatch, name: str, flags: tuple[str, ...]
) -> None:
    path = shutil.which(name)
    if path is None:
        pytest.skip(f"{name} not installed")
    monkeypatch.setenv("SHELL", path)
    assert resolve_shell() == (path, *flags)


def test_resolve_shell_falls_back_when_env_shell_is_bogus(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("SHELL", "/nonexistent/shell")
    argv = resolve_shell()
    assert Path(argv[0]).name in ("bash", "zsh")


def test_host_label_maps_darwin_to_macos(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("platform.system", lambda: "Darwin")
    monkeypatch.setattr("platform.mac_ver", lambda: ("14.5", ("", "", ""), ""))
    assert host_label() == "macOS 14.5"


def test_host_label_linux_names_the_distro(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("platform.system", lambda: "Linux")
    monkeypatch.setattr(
        "platform.freedesktop_os_release", lambda: {"PRETTY_NAME": "Arch Linux"}
    )
    assert host_label() == "Arch Linux"


def test_host_label_linux_falls_back_when_no_os_release(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("platform.system", lambda: "Linux")

    def _raise() -> dict[str, str]:
        raise OSError("no /etc/os-release")

    monkeypatch.setattr("platform.freedesktop_os_release", _raise)
    assert host_label() == "Linux"


def test_shell_prompt_line_names_the_dialect_and_os(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        "chief.tools.shell.prompt.resolve_shell", lambda: ("/opt/bin/zsh", "-f")
    )
    monkeypatch.setattr("platform.system", lambda: "Linux")
    monkeypatch.setattr(
        "platform.freedesktop_os_release", lambda: {"PRETTY_NAME": "Ubuntu 22.04"}
    )
    line = shell_prompt_line()
    assert "zsh" in line and "/opt/bin" not in line
    assert "Ubuntu 22.04" in line


# ---- command execution ----------------------------------------------------------


async def test_workspace_dir_is_created_and_is_cwd(
    shell: ShellService, tmp_path: Path
) -> None:
    result = await shell.run("s1", "pwd")
    assert result["stdout"] == str((tmp_path / "ws").resolve())
    assert (tmp_path / "ws").is_dir()
    await shell.aclose()


async def test_state_persists_within_a_thread(shell: ShellService) -> None:
    await shell.run("s1", "export WHO=alice && mkdir -p sub && cd sub")
    result = await shell.run("s1", "echo $WHO $(basename $(pwd))")
    assert result["stdout"] == "alice sub"
    await shell.aclose()


async def test_env_is_inherited(
    shell: ShellService, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Full env inheritance is deliberate (host-native, owner-accepted).
    monkeypatch.setenv("CHIEF_TEST_MARKER", "inherited-42")
    result = await shell.run("env-check", "echo $CHIEF_TEST_MARKER")
    assert result["stdout"] == "inherited-42"
    await shell.aclose()


async def test_chiefs_own_virtualenv_is_not_inherited(
    shell: ShellService, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("VIRTUAL_ENV", "/chief/.venv")
    result = await shell.run("venv-check", 'echo "[$VIRTUAL_ENV]"')
    assert result["stdout"] == "[]"
    await shell.aclose()


async def test_which_of_chiefs_two_jobs_this_is_is_not_inherited(
    shell: ShellService, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Another chief started there, as by its tests, would wait for a turn."""
    for name in JOB_ENVS:
        monkeypatch.setenv(name, "boot")
    result = await shell.run("job-check", f"env | grep -E '{'|'.join(JOB_ENVS)}'")
    assert result["stdout"] == ""
    await shell.aclose()


async def test_a_virtualenv_a_command_sets_itself_still_works(
    shell: ShellService,
) -> None:
    result = await shell.run(
        "venv-set", "export VIRTUAL_ENV=/pkg/.venv; echo $VIRTUAL_ENV"
    )
    assert result["stdout"] == "/pkg/.venv"
    await shell.aclose()


async def test_timeout_kills_and_respawns(tmp_path: Path) -> None:
    shell = ShellService(
        workspace_dir=str(tmp_path), timeout_seconds=0.4, output_limit=10_000
    )
    result = await shell.run("s1", "sleep 30")
    assert result["exit_code"] == TIMEOUT_EXIT_CODE

    # The hung shell was respawned: the next command runs on a fresh one.
    after = await shell.run("s1", "echo back")
    assert after["stdout"] == "back"
    assert after["exit_code"] == 0
    await shell.aclose()


async def test_a_cancelled_command_is_killed_not_left_to_answer_the_next(
    shell: ShellService,
) -> None:
    # Cancelling a subagent mid-shell-call (/cancel) must stop the command and
    # leave the shell in sync — not hand its output to the next caller.
    running = asyncio.create_task(shell.run("s1", "sleep 0.3; echo FIRST"))
    await asyncio.sleep(0.1)
    running.cancel()
    await asyncio.gather(running, return_exceptions=True)
    after = await shell.run("s1", "echo SECOND")
    assert after["stdout"] == "SECOND"
    await asyncio.sleep(0.4)
    assert (await shell.run("s1", "echo THIRD"))["stdout"] == "THIRD"
    await shell.aclose()


def test_tool_descriptions_name_the_real_instance_dir(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    instance = tmp_path / "elsewhere"
    monkeypatch.setenv("CHIEF_HOME", str(instance))
    registry = ToolRegistry()
    service = ShellService(
        workspace_dir=str(tmp_path), timeout_seconds=5.0, output_limit=100
    )
    register_shell_tool(registry, service)
    register_file_tools(registry, tmp_path)
    described = {spec.name: spec.description for spec in registry.specs()}
    for name in ("shell", "read_file"):
        assert f"`{instance}`" in described[name]
        assert "~/.chief" not in described[name]


async def test_registered_tool_passes_timeout_through(tmp_path: Path) -> None:
    # The agent-supplied `timeout` arg reaches the shell: a 0.4s cap kills `sleep 30`
    # instead of waiting out the 120s service default.
    shell = ShellService(
        workspace_dir=str(tmp_path), timeout_seconds=120.0, output_limit=10_000
    )
    registry = ToolRegistry()
    register_shell_tool(registry, shell)
    call = ToolCall(
        id="1", name="shell", arguments={"command": "sleep 30", "timeout": 0.4}
    )
    out = await registry.dispatch(call, ToolContext("t1", "socket"))
    assert f"exit code {TIMEOUT_EXIT_CODE}" in out
    await shell.aclose()


async def test_output_cap_truncates(tmp_path: Path) -> None:
    shell = ShellService(
        workspace_dir=str(tmp_path), timeout_seconds=5.0, output_limit=100
    )
    result = await shell.run("s1", "yes chief | head -200")
    assert result["truncated"] is True
    assert len(result["stdout"]) <= 100
    assert result["exit_code"] == 0  # the command itself completed
    await shell.aclose()


@pytest.mark.parametrize(
    "command", ["echo 'unterminated", "echo hi \\"], ids=["quote", "dangling"]
)
async def test_syntax_error_rejected_without_touching_the_shell(
    shell: ShellService, command: str
) -> None:
    await shell.run("s1", "export KEEP=1")
    bad = await shell.run("s1", command)
    assert bad["exit_code"] == SYNTAX_ERROR_EXIT_CODE
    assert bad["stderr"]

    # The persistent shell was never disturbed: its state survives the rejection.
    kept = await shell.run("s1", "echo $KEEP")
    assert kept["stdout"] == "1"
    await shell.aclose()


async def test_syntax_check_timeout_lets_the_command_proceed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # A parse-check process that never returns must not hang the real command forever
    # — it is killed by its own bounded timeout and treated as "no syntax error found".
    from chief.tools.shell import host

    hang_script = tmp_path / "hang_shell.sh"
    hang_script.write_text("#!/bin/sh\nsleep 30\n")
    hang_script.chmod(0o755)
    monkeypatch.setattr(host, "_SYNTAX_CHECK_TIMEOUT_SECONDS", 0.2)

    result = await host._shell_syntax_error((str(hang_script),), "echo hi")

    assert result is None


async def test_shell_death_reports_distinct_code(shell: ShellService) -> None:
    result = await shell.run("s1", "exit 7")
    assert result["exit_code"] == SHELL_DIED_EXIT_CODE

    # A fresh shell serves the next command.
    after = await shell.run("s1", "echo alive")
    assert after["stdout"] == "alive"
    await shell.aclose()


# ---- the registered tool surface ------------------------------------------------


async def test_registered_tool_runs_on_host(shell: ShellService) -> None:
    registry = ToolRegistry()
    register_shell_tool(registry, shell)
    assert "shell" in {spec.name for spec in registry.specs()}
    out = await registry.dispatch(_call("echo from-tool"), ToolContext("t1", "socket"))
    assert out == "from-tool"
    failed = await registry.dispatch(_call("false"), ToolContext("t1", "socket"))
    assert "exit code 1" in failed
    await shell.aclose()


async def test_registered_tool_is_gated_not_read_only(shell: ShellService) -> None:
    # shell mutates the host — it must not be read-only, or the gate would auto-approve
    # every command without ever raising a card.
    registry = ToolRegistry()
    register_shell_tool(registry, shell)
    spec = next(s for s in registry.specs() if s.name == "shell")
    assert spec.read_only is False
    await shell.aclose()


async def test_registered_tool_isolates_by_thread_context(shell: ShellService) -> None:
    registry = ToolRegistry()
    register_shell_tool(registry, shell)
    await registry.dispatch(_call("export WHO=alice"), ToolContext("task-a", "socket"))
    await registry.dispatch(_call("export WHO=bob"), ToolContext("task-b", "socket"))
    a = await registry.dispatch(_call("echo $WHO"), ToolContext("task-a", "socket"))
    b = await registry.dispatch(_call("echo $WHO"), ToolContext("task-b", "socket"))
    assert a == "alice"
    assert b == "bob"
    await shell.aclose()


async def test_registered_tool_surfaces_spawn_failure(tmp_path: Path) -> None:
    # Point the service at an unspawnable shell: the tool surfaces the failure as an
    # error string instead of raising into the loop.
    service = ShellService(
        workspace_dir=str(tmp_path), timeout_seconds=1.0, output_limit=100
    )
    service._host = ShellHost(
        workdir=str(tmp_path),
        timeout=1.0,
        output_limit=100,
        argv=("/nonexistent/shell",),
    )
    registry = ToolRegistry()
    register_shell_tool(registry, service)
    out = await registry.dispatch(_call("echo hi"), ToolContext("t1", "socket"))
    assert "unavailable" in out


async def test_cwd_follows_the_threads_shell(tmp_path: Path) -> None:
    (tmp_path / "sub").mkdir()
    host = ShellHost(workdir=str(tmp_path), timeout=5.0, output_limit=10)
    try:
        assert await host.cwd("t") == str(tmp_path)  # no shell yet
        await host.execute("t", "cd sub")
        assert await host.cwd("t") == str(tmp_path / "sub")
    finally:
        await host.aclose()


async def test_a_network_run_is_one_shot_in_its_directory(tmp_path: Path) -> None:
    other = tmp_path / "other"
    other.mkdir()
    host = ShellHost(workdir=str(tmp_path), timeout=5.0, output_limit=10_000)
    try:
        await host.execute("t", "export KEEP=1")
        ran = await host.execute(
            "t", 'export X=1; pwd; echo "[$KEEP]"', network_cwd=str(other)
        )
        assert ran.stdout == f"{other}\n[]"
        after = await host.execute("t", 'pwd; echo "[$X]"')
        assert after.stdout == f"{tmp_path}\n[]"
    finally:
        await host.aclose()


# ---- network ---------------------------------------------------------------------

_UNRESOLVED = "(echo 'Could not resolve host: x' >&2; exit 6)"


def _networked(
    tmp_path: Path, *, network_argv: tuple[str, ...] | None
) -> tuple[ToolRegistry, ShellService]:
    service = ShellService(
        workspace_dir=str(tmp_path),
        timeout_seconds=5.0,
        output_limit=10_000,
        network_argv=network_argv,
    )
    registry = ToolRegistry()
    register_shell_tool(registry, service, network=NetworkRules())
    return registry, service


async def test_a_known_network_command_is_held_unrun(tmp_path: Path) -> None:
    registry, service = _networked(tmp_path, network_argv=resolve_shell())
    held = await registry.dispatch(_call("curl x; touch ran"), ToolContext("t", "cli"))
    assert isinstance(held, NeedsNetwork) and held.cwd == str(tmp_path)
    assert not (tmp_path / "ran").exists()
    await service.aclose()


async def test_a_network_failure_is_held_with_the_directory_before_it(
    tmp_path: Path,
) -> None:
    (tmp_path / "sub").mkdir()
    registry, service = _networked(tmp_path, network_argv=resolve_shell())
    context = ToolContext("t", "cli")
    await registry.dispatch(_call("cd sub"), context)
    held = await registry.dispatch(_call(f"cd ..; {_UNRESOLVED}"), context)
    assert isinstance(held, NeedsNetwork) and held.cwd == str(tmp_path / "sub")
    await service.aclose()


async def test_an_app_command_is_held_unrun(tmp_path: Path) -> None:
    registry, service = _networked(tmp_path, network_argv=resolve_shell())
    held = await registry.dispatch(
        _call("imsg send --to +14155551212 --text hi; touch ran"),
        ToolContext("t", "cli"),
    )
    assert isinstance(held, NeedsNetwork) and held.cwd == str(tmp_path)
    assert held.apps
    assert not (tmp_path / "ran").exists()
    await service.aclose()


async def test_an_apple_event_the_wall_stops_is_held_for_the_network(
    tmp_path: Path,
) -> None:
    # A script the list does not catch: the wall's refusal is the only signal.
    denied = (
        "(echo 'execution error: Finder got an error: Application isn’t "
        "running. (-600)' >&2; exit 1)"
    )
    registry, service = _networked(tmp_path, network_argv=resolve_shell())
    here = str(tmp_path)
    held = await registry.dispatch(_call(denied), ToolContext("t", "cli"))
    assert isinstance(held, NeedsNetwork) and held.cwd == here and held.apps
    # With a network alone the wall is still there, so it is held again.
    online = ToolContext("t", "cli", network_cwd=here)
    held = await registry.dispatch(_call(denied), online)
    assert isinstance(held, NeedsNetwork) and held.cwd == here and held.apps
    # With both, macOS itself said so.
    full = ToolContext("t", "cli", network_cwd=here, apps=True)
    assert not isinstance(await registry.dispatch(_call(denied), full), NeedsNetwork)
    await service.aclose()


@pytest.mark.parametrize("own", [False, True])
async def test_each_grant_runs_in_its_own_walls(tmp_path: Path, own: bool) -> None:
    def walls(name: str) -> tuple[str, ...]:
        return ("env", f"WALLS={name}", *resolve_shell())

    async def reads_all(thread: str) -> bool:
        return not own

    service = ShellService(
        workspace_dir=str(tmp_path),
        timeout_seconds=5.0,
        output_limit=10_000,
        argv=walls("offline"),
        network_argv=walls("apps"),
        internet_argv=walls("internet"),
        own_argv=walls("own offline"),
        own_network_argv=walls("own apps"),
        own_internet_argv=walls("own internet"),
        reads_all=reads_all,
    )

    async def ran(**grant: Any) -> str:
        return str((await service.run("t", "echo $WALLS", **grant))["stdout"])

    here, prefix = str(tmp_path), "own " if own else ""
    assert await ran() == f"{prefix}offline"
    assert await ran(network_cwd=here) == f"{prefix}internet"
    assert await ran(network_cwd=here, apps=True) == f"{prefix}apps"
    await service.aclose()


@pytest.mark.parametrize("guests", [False, True])
@pytest.mark.parametrize("own", [False, True])
async def test_a_chat_with_guests_runs_in_the_guest_walls(
    tmp_path: Path, own: bool, guests: bool
) -> None:
    def walls(name: str) -> tuple[str, ...]:
        return ("env", f"WALLS={name}", *resolve_shell())

    async def reads_all(thread: str) -> bool:
        return not own

    async def walls_of(key: ShellKey) -> Walls | None:
        return Walls() if guests else None

    service = _guest_service(tmp_path, walls, reads_all, walls_of)
    where = "guest " if guests else ""
    prefix = f"{where}own " if own else where
    here = str(tmp_path)
    assert await _ran(service) == f"{prefix}offline"
    assert await _ran(service, network_cwd=here) == f"{prefix}internet"
    assert await _ran(service, network_cwd=here, apps=True) == f"{prefix}apps"
    await service.aclose()


async def test_a_shell_nobody_places_sees_nothing_of_the_workspace(
    tmp_path: Path,
) -> None:
    built: list[Walls] = []
    service = _guest_service(tmp_path, _walls, None, None)
    guest = service.guest_walls
    assert guest is not None

    def record(found: Walls) -> Sandbox:
        built.append(found)
        return guest(found)

    service.guest_walls = record
    stdout = (await service.run(ShellKey(None), "echo $WALLS"))["stdout"]
    assert stdout == "guest own offline"
    assert built == [Walls(closed=tmp_path)]
    await service.aclose()


def _walls(name: str) -> tuple[str, ...]:
    return ("env", f"WALLS={name}", *resolve_shell())


def _guest_service(
    tmp_path: Path,
    walls: Callable[[str], tuple[str, ...]],
    reads_all: ReadsAll | None,
    walls_of: Callable[[ShellKey], Awaitable[Walls | None]] | None,
) -> ShellService:
    """A service whose owner and guest walls each name themselves in ``$WALLS``."""
    guest = Sandbox(
        argv=walls("guest offline"),
        problem=None,
        network_argv=walls("guest apps"),
        internet_argv=walls("guest internet"),
        own_argv=walls("guest own offline"),
        own_network_argv=walls("guest own apps"),
        own_internet_argv=walls("guest own internet"),
    )
    return ShellService(
        workspace_dir=str(tmp_path),
        timeout_seconds=5.0,
        output_limit=10_000,
        argv=walls("offline"),
        network_argv=walls("apps"),
        internet_argv=walls("internet"),
        own_argv=walls("own offline"),
        own_network_argv=walls("own apps"),
        own_internet_argv=walls("own internet"),
        reads_all=reads_all,
        guest_walls=lambda found: guest,
        walls_of=walls_of,
    )


async def _ran(service: ShellService, **grant: Any) -> str:
    return str((await service.run("t", "echo $WALLS", **grant))["stdout"])


async def test_an_unsandboxed_failure_is_just_a_result(tmp_path: Path) -> None:
    registry, service = _networked(tmp_path, network_argv=None)
    result = await registry.dispatch(_call(_UNRESOLVED), ToolContext("t", "cli"))
    assert not isinstance(result, NeedsNetwork) and "exit code 6" in result
    await service.aclose()


async def test_a_granted_call_runs_in_its_directory(tmp_path: Path) -> None:
    (tmp_path / "d").mkdir()
    registry, service = _networked(tmp_path, network_argv=resolve_shell())
    granted = ToolContext("t", "cli", network_cwd=str(tmp_path / "d"))
    result = await registry.dispatch(_call("curl -V >/dev/null; touch ran"), granted)
    assert not isinstance(result, NeedsNetwork)
    assert (tmp_path / "d" / "ran").exists()
    await service.aclose()


async def test_without_network_rules_nothing_is_held(
    tmp_path: Path, shell: ShellService
) -> None:
    registry = ToolRegistry()
    register_shell_tool(registry, shell)
    result = await registry.dispatch(
        _call("curl -V >/dev/null 2>&1; touch ran"), ToolContext("t", "cli")
    )
    assert not isinstance(result, NeedsNetwork)
    assert (tmp_path / "ws" / "ran").exists()
    await shell.aclose()


async def test_a_shell_starts_in_its_threads_own_folder(tmp_path: Path) -> None:
    folders: dict[str, Path] = {}

    async def start_dir(thread_key: str) -> Path | None:
        return folders.get(thread_key)

    service = ShellService(str(tmp_path), 5.0, 10_000, start_dir=start_dir)

    async def pwd(thread_key: str) -> str:
        ran = (await service.run(thread_key, "pwd -P"))["stdout"]
        assert ran == await service.cwd(thread_key)
        return str(ran)

    home, own = str(tmp_path.resolve()), tmp_path.resolve() / "own"
    own.mkdir()
    try:
        assert await pwd("a") == home
        folders["a"] = own
        assert await pwd("a") == str(own)
        assert await pwd("b") == home
        await service.run("a", "mkdir sub && cd sub")
        assert await pwd("a") == str(own / "sub")  # not moved back every call
        del folders["a"]
        assert await pwd("a") == home
    finally:
        await service.aclose()


@pytest.mark.parametrize("asks_first", [False, True])
async def test_a_folder_remade_at_the_same_path_gets_a_new_shell(
    tmp_path: Path, asks_first: bool
) -> None:
    own = tmp_path.resolve() / "own"

    async def start_dir(thread_key: str) -> Path | None:
        return own

    service = ShellService(str(tmp_path), 5.0, 10_000, start_dir=start_dir)
    own.mkdir()
    try:
        await service.run("a", "KEPT=yes")
        assert (await service.run("a", "echo $KEPT"))["stdout"] == "yes"
        own.rmdir()
        own.mkdir()
        (own / "new.txt").touch()
        if asks_first:
            assert await service.cwd("a") == str(own)
        assert (await service.run("a", "ls"))["stdout"] == "new.txt"
    finally:
        await service.aclose()


async def test_subagents_and_schedules_get_a_shell_per_thread(tmp_path: Path) -> None:
    async def start_dir(thread_key: str) -> Path | None:
        return own

    own = tmp_path.resolve() / "own"
    own.mkdir()
    service = ShellService(str(tmp_path), 5.0, 10_000, start_dir=start_dir)
    mine = service.key_for(ToolContext("a", "web"))
    theirs = service.key_for(ToolContext("a", "web", subagent="sub:a:1"))
    assert service.key_for(ToolContext("a", "web", subagent="sub:a:2")) == theirs
    assert len({mine, theirs, service.key_for(None), ShellKey("a", schedule=1)}) == 4
    try:
        assert await service.cwd(theirs) == await service.cwd("a") == str(own)
        # A schedule is written for the workspace, whatever its chat's folder.
        home = str(tmp_path)
        assert await service.cwd(ShellKey("a", schedule=1)) == home
        assert await service.cwd(service.key_for(None)) == home
    finally:
        await service.aclose()
