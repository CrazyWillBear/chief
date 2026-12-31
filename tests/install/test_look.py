"""How the installer's output looks: on a terminal, in a log, and on an old one."""

import fcntl
import os
import pty
import re
import struct
import subprocess
import sys
import termios
from pathlib import Path

import pytest

from chief.home import code_dir
from chief.install import look
from chief.install.account_setup import StepFailed, run_steps
from chief.install.account_steps import Step
from chief.install.wizard_io import WizardIO
from tests.install.fakes import RecordingRunner

_PROSE = "chief runs as its own account on this computer, never as you — " * 3
_ARGV = ("sudo", "install", "-m", "0644", "/tmp/a b/" + "x" * 30, "/etc/" + "y" * 30)
_CODES = re.compile(r"\x1b\[[0-9;]*m")

_PYTHON = f"""
import sys
from chief.install import look
print(look.heading("A question?", {_PROSE!r}))
print(look.ok({_PROSE!r}))
print(look.warn({_PROSE!r}))
print(look.bullet({_PROSE!r}))
print(look.command({_ARGV!r}))
print(look.error({_PROSE!r}))
"""
_SHELL = f"""
source {code_dir()}/bootstrap.sh
part 2 "Chief's own account"
note '{_PROSE}'
ok '{_PROSE}'
miss '{_PROSE}'
(fail '{_PROSE}') || true
"""
_HALVES = {"python": (sys.executable, "-c", _PYTHON), "shell": ("bash", "-c", _SHELL)}


def _env(**changes: str) -> dict[str, str]:
    kept = {k: v for k, v in os.environ.items() if k not in ("NO_COLOR", "COLUMNS")}
    kept = {k: v for k, v in kept.items() if not k.startswith("LC_")}
    return kept | {"TERM": "xterm-256color", "LANG": "en_US.UTF-8"} | changes


def _on_a_terminal(argv: tuple[str, ...], columns: int, **env: str) -> str:
    """Run a command in a terminal of that width and return what it shows."""
    pid, terminal = pty.fork()
    if pid == 0:
        fcntl.ioctl(1, termios.TIOCSWINSZ, struct.pack("HHHH", 24, columns, 0, 0))
        os.execvpe(argv[0], argv, _env(**env))
    shown = b""
    while True:
        try:
            chunk = os.read(terminal, 4096)
        except OSError:  # Linux says so when the other end is closed
            break
        if not chunk:
            break
        shown += chunk
    os.close(terminal)
    assert os.waitstatus_to_exitcode(os.waitpid(pid, 0)[1]) == 0, shown.decode()
    return shown.decode().replace("\r\n", "\n")


@pytest.mark.parametrize("half", _HALVES)
@pytest.mark.parametrize("columns", [60, 80, 120])
def test_a_terminal_gets_colour_and_lines_that_fit(half: str, columns: int) -> None:
    shown = _on_a_terminal(_HALVES[half], columns)
    assert re.search(r"\x1b\[(0;)?1m", shown) and "✓" in shown
    lines = _CODES.sub("", shown).splitlines()
    assert max(map(len, lines)) <= min(columns, 80)
    assert max(map(len, lines)) > 50  # and they use the room there is


@pytest.mark.parametrize("half", _HALVES)
@pytest.mark.parametrize("env", [{"NO_COLOR": "1"}, {"TERM": "dumb"}])
def test_no_colour_where_it_isnt_wanted(half: str, env: dict[str, str]) -> None:
    assert "\x1b" not in _on_a_terminal(_HALVES[half], 80, **env)


@pytest.mark.parametrize("half", _HALVES)
def test_a_log_gets_plain_text_with_each_message_on_one_line(half: str) -> None:
    done = subprocess.run(_HALVES[half], env=_env(), capture_output=True, text=True)
    assert done.returncode == 0 and "\x1b" not in done.stdout + done.stderr
    assert done.stdout.count(_PROSE.strip()) >= 3


@pytest.mark.parametrize("half", _HALVES)
@pytest.mark.parametrize("env", [{"LANG": "C"}, {"LC_ALL": "C"}])
def test_a_terminal_without_unicode_gets_ascii(half: str, env: dict[str, str]) -> None:
    shown = _on_a_terminal(_HALVES[half], 80, **env)
    marks = shown.replace("—", "") if half == "shell" else shown  # the test's own dash
    assert marks.isascii() and "  ok " in _CODES.sub("", marks)


_TEMP = "/var/folders/8x/k3v9q1wd2m7_x4c8p5zt6b0h0000gn/T/chief-account.ab12cd34/"
_SCRIPT = """! grep -qsF "$1" "$0" || { rm -f "$0"; echo 'it is gone'; } && """ * 3


@pytest.mark.parametrize("columns", [60, 80, 120])
@pytest.mark.parametrize(
    "argv",
    [
        _ARGV,
        ("sudo", "install", "-m", "0644", _TEMP + "com.chief.relay.plist", "/etc/x"),
        ("sudo", "sh", "-c", _SCRIPT, "name", ""),
        ("sudo", "curl", "-o", "x", "https://example.test/" + "y" * 200),
    ],
    ids=["short", "path", "script", "unbroken"],
)
def test_a_command_fits_and_still_pastes_as_that_command(
    argv: tuple[str, ...], columns: int
) -> None:
    """The owner approves it as shown, and may paste it to try it again."""
    show = f"from chief.install import look; print(look.command({argv!r}))"
    shown = _CODES.sub("", _on_a_terminal((sys.executable, "-c", show), columns))
    lines = shown.splitlines()
    assert max(map(len, lines)) <= columns
    assert not any(line.strip() == "\\" for line in lines)
    pasted = shown.replace("sudo", "printf '%s\\0' sudo", 1)
    run = subprocess.run(["bash", "-c", pasted], capture_output=True, text=True)
    assert tuple(run.stdout.split("\0")[:-1]) == argv


def test_a_path_too_long_for_a_line_is_cut_after_a_slash() -> None:
    argv = ("install", _TEMP + "com.chief.relay.plist", "/etc/x")
    show = f"from chief.install import look; print(look.command({argv!r}))"
    shown = _CODES.sub("", _on_a_terminal((sys.executable, "-c", show), 80))
    cut = [f"{_TEMP}\\", "com.chief.relay.plist \\"]
    assert shown.splitlines() == ["      install \\", *cut, "        /etc/x"]


def test_the_default_answer_is_spelled_out() -> None:
    assert look.entry("account name", "chief") == "  > account name [Enter = chief]: "
    assert look.entry("the same again") == "  > the same again: "


@pytest.mark.parametrize(("code", "told"), [(0, False), (1, True), (3, True)])
def test_a_script_that_stops_says_where_and_keeps_its_exit_code(
    code: int, told: bool
) -> None:
    script = f"source {code_dir()}/bootstrap.sh; part 3 Home >/dev/null; "
    script += f"trap 'stopped $?' EXIT; (exit {code})"
    done = subprocess.run(["bash", "-c", script], capture_output=True, text=True)
    assert done.returncode == code
    assert ("part 3 of 5" in done.stderr) is told


def test_install_sh_run_by_bootstrap_starts_no_second_introduction(
    tmp_path: Path,
) -> None:
    def intro(**env: str) -> bool:
        for name in ("uv", "sudo"):
            (tmp_path / name).write_text("#!/bin/sh\nexit 1\n")
            (tmp_path / name).chmod(0o755)
        path = f"{tmp_path}:{os.environ['PATH']}"
        done = subprocess.run(
            ["bash", str(code_dir() / "install.sh"), "--non-interactive"],
            env={"HOME": str(tmp_path), "PATH": path, **env},
            capture_output=True,
            text=True,
            start_new_session=True,
        )
        assert done.returncode == 1
        return "1 of 5" in done.stdout

    assert intro()
    assert not intro(CHIEF_INSTALL_BEGUN="1")


def test_steps_are_counted_and_a_failure_shows_its_command() -> None:
    steps = tuple(Step(f"do {name}", ("touch", f"/a b/{name}")) for name in "xyz")
    said: list[str] = []
    with pytest.raises(StepFailed) as failed:
        run_steps(steps, WizardIO(say=said.append), RecordingRunner(fail="/y"))
    assert said == ["  1 of 3  Do x", "  2 of 3  Do y"]
    told, command = failed.value.shown.split("\n")
    assert "step 2 of 3 failed (1)" in told and told.endswith("do y")
    assert command.strip() == "touch '/a b/y'"


@pytest.mark.parametrize(("command", "told"), [("web-url", 0), ("await-health", 1)])
def test_a_config_warning_is_shown_by_the_first_of_two_commands(
    tmp_path: Path, command: str, told: int
) -> None:
    """install.sh runs one after the other, and the owner saw it twice."""
    backend = "{base_url: 'https://x.test', reasoning_effort: high}"
    config = f"web_port: 1\nprovider_backends:\n  x: {backend}\n"
    (tmp_path / "config.yaml").write_text(config)
    argv = [sys.executable, "-m", "chief.install", command]
    argv += ["--timeout", "0"] if command == "await-health" else []
    env = _env(CHIEF_HOME=str(tmp_path))
    done = subprocess.run(argv, env=env, capture_output=True, text=True)
    assert done.stderr.count("no longer do anything") == told
    assert "WARNING" not in done.stderr
