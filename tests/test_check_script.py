"""scripts/check.sh runs every test file in exactly one group, and stops cleanly.

CI's jobs, which each call it with some of the groups, run every file once too.
A file with browser tests also runs once in a browser group, for those tests.

Nothing real runs here. A fake ``uv`` and ``df`` sit first on PATH and record each
call the script makes. Knobs make the fake misbehave on purpose: ``FAIL`` fails a
call, ``DIE`` kills one with a signal, ``HANG`` blocks it on a child process,
``TRACK`` records how many calls run at once, and ``PROBE_EXIT`` is the browser
probe's answer.
"""

import json
import os
import shutil
import signal
import subprocess
import sys
import time
from collections.abc import Callable
from contextlib import suppress
from pathlib import Path
from typing import TypedDict

import pytest
import yaml

pytest_plugins = ["pytester"]

REPO = Path(__file__).resolve().parent.parent
# Spelled in two halves so that check.sh doesn't deal this file to a browser group.
BROWSER_MARK = "mark." + "browser"
SCRIPT = REPO / "scripts" / "check.sh"
CI_JOBS = yaml.safe_load((REPO / ".github/workflows/ci.yml").read_text())["jobs"]
# One group per entry the real repo starts: ruff, format, mypy, daemon1-4,
# squads1-3, rest1-3, boot1-2, web, top, browser1-3.
REAL_GROUPS = 20
NEW_TESTS = [
    "tests/newthing/test_a.py",
    "tests/squads/deeper/test_b.py",
    "tests/squads/test_c_daemon.py",
    "tests/test_d.py",
]
HEALTHY_DF = (
    "Filesystem Inodes IUsed IFree IUse% Mounted on\ntmpfs 1000000 10 999990 1% /"
)
GNU_LOW_DF = "Filesystem Inodes IUsed IFree IUse% Mounted on\ntmpfs 1000 990 10 99% /"
MACOS_LOW_DF = (
    "Filesystem 512-blocks Used Available Capacity iused ifree %iused Mounted on\n"
    "/dev/disk3s5 976490576 1000 90 92% 42 1 98% /System/Volumes/Data"
)
NO_INODE_COUNTS_DF = "Filesystem Inodes IUsed IFree IUse% Mounted on\nbtrfs 0 0 0 - /"

FAKE_UV = """
import json, os, signal, subprocess, sys, time
from pathlib import Path

argv = sys.argv[1:]
if argv[:3] == ["run", "python", "-c"]:
    sys.exit(int(os.environ.get("PROBE_EXIT", "0")))
calls = Path(os.environ["CALLS"])
running = calls / "running"
tracking = bool(os.environ.get("TRACK"))
if tracking:
    running.mkdir(exist_ok=True)
    (running / str(os.getpid())).touch()
record = {
    "argv": argv,
    "TMPDIR": os.environ.get("TMPDIR"),
    "CHIEF_REQUIRE_SANDBOX": os.environ.get("CHIEF_REQUIRE_SANDBOX"),
    "running": len(list(running.iterdir())) if tracking else 0,
}
(calls / f"{os.getpid()}.json").write_text(json.dumps(record))
if os.environ.get("HANG"):
    sleeper = subprocess.Popen(["sleep", "300"], start_new_session=True)
    pending = calls / f"{sleeper.pid}.tmp"
    pending.write_text(str(sleeper.pid))
    pending.rename(calls / f"{sleeper.pid}.pid")
    sleeper.wait()
status = 0
fail = os.environ.get("FAIL")
if fail and fail in argv:
    print("FAILED tests/x.py::test_y - boom")
    status = 1
    print("1 failed, 2 passed in 0.03s")
if os.environ.get("DIE") in argv:
    print(*(f"line {n}" for n in range(1, 31)), sep="\\n", end="", flush=True)
    os.kill(os.getpid(), signal.SIGALRM)
if tracking:
    time.sleep(0.2)
    (running / str(os.getpid())).unlink()
sys.exit(status)
"""

FAKE_DF = """
import os, sys
sys.stdout.write(os.environ["FAKE_DF"] + "\\n")
"""


class Call(TypedDict):
    argv: list[str]
    TMPDIR: str
    CHIEF_REQUIRE_SANDBOX: str | None
    running: int


def _executable(path: Path, text: str) -> None:
    path.write_text(text)
    path.chmod(0o755)


def _env(root: Path, *, df: str = HEALTHY_DF, **knobs: str) -> dict[str, str]:
    """A script environment with the fake ``uv`` and ``df`` first on PATH."""
    bin_dir = root / "bin"
    bin_dir.mkdir(parents=True)
    _executable(bin_dir / "uv", f"#!{sys.executable}\n{FAKE_UV}")
    _executable(bin_dir / "df", f"#!{sys.executable}\n{FAKE_DF}")
    calls = root / "calls"
    calls.mkdir()
    (root / "tmp").mkdir()
    # The caller's CHIEF_REQUIRE_* must not leak in: the assertions need the script
    # itself to set the sandbox one, and a test of its own sets the browser one.
    env = {k: v for k, v in os.environ.items() if not k.startswith("CHIEF_REQUIRE_")}
    env["PATH"] = f"{bin_dir}{os.pathsep}{os.environ['PATH']}"
    env.update(TMPDIR=str(root / "tmp"), CALLS=str(calls), FAKE_DF=df, **knobs)
    return env


def _run(
    script: Path, env: dict[str, str], *args: str
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["/bin/bash", str(script), *args],
        env=env,
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )


def _calls(env: dict[str, str]) -> list[Call]:
    calls = sorted(Path(env["CALLS"]).glob("*.json"))
    return [json.loads(path.read_text()) for path in calls]


def _is_pytest(call: Call) -> bool:
    return call["argv"][:2] == ["run", "pytest"]


def _is_browser(call: Call) -> bool:
    argv = call["argv"]
    return _is_pytest(call) and "-m" in argv and argv[argv.index("-m") + 1] == "browser"


def _files(call: Call) -> list[str]:
    return [arg for arg in call["argv"] if arg.endswith(".py")]


def _browser_files() -> list[str]:
    return [f for f in _test_files() if BROWSER_MARK in (REPO / f).read_text()]


def _run_folder(env: dict[str, str]) -> Path:
    (folder,) = Path(env["TMPDIR"]).glob("chief-check.*")
    return folder


def _test_files() -> list[str]:
    tests = REPO / "tests"
    found = [p for pattern in ("test_*.py", "*_test.py") for p in tests.rglob(pattern)]
    return sorted(p.relative_to(REPO).as_posix() for p in found)


def _recorded_pids(calls: Path) -> list[int]:
    """Fake ``uv`` processes, then the sleeps they started."""
    fakes = [int(p.stem) for p in calls.glob("*.json")]
    sleepers = [int(p.stem) for p in calls.glob("*.pid")]
    return fakes + sleepers


def _alive(pid: int) -> bool:
    """True if ``pid`` is running; a zombie counts as gone."""
    state = subprocess.run(
        ["ps", "-o", "stat=", "-p", str(pid)],
        capture_output=True,
        text=True,
        check=False,
    ).stdout.strip()
    return bool(state) and not state.startswith("Z")


def _wait_until(condition: Callable[[], bool], timeout: float = 30) -> None:
    deadline = time.monotonic() + timeout
    while not condition():
        assert time.monotonic() < deadline, "timed out waiting"
        time.sleep(0.05)


def _kill_quietly(pid: int) -> None:
    with suppress(ProcessLookupError):
        os.kill(pid, signal.SIGKILL)


@pytest.mark.parametrize("where", ["one machine", "CI"])
def test_every_test_file_runs_in_exactly_one_group(tmp_path: Path, where: str) -> None:
    env = _env(tmp_path)
    jobs = [""]
    if where == "CI":
        jobs = CI_JOBS["groups"]["strategy"]["matrix"]["groups"]
        (check,) = (
            step
            for step in CI_JOBS["groups"]["steps"]
            if step.get("run") == "scripts/check.sh ${{ matrix.groups }}"
        )
        # A runner that lost its browser must fail, not skip.
        assert check["env"]["CHIEF_REQUIRE_BROWSER"] == "1"
    for groups in jobs:
        result = _run(SCRIPT, env, *groups.split())
        assert result.returncode == 0, result.stdout + result.stderr
    calls = _calls(env)

    plain = [c for c in calls if _is_pytest(c) and not _is_browser(c)]
    assert sorted(f for c in plain for f in _files(c)) == _test_files()
    browser = [c for c in calls if _is_browser(c)]
    assert sorted(f for c in browser for f in _files(c)) == _browser_files()
    # A pytest call with no file would run the whole suite.
    assert all(_files(c) for c in plain + browser)

    argvs = [call["argv"] for call in calls]
    for command in (
        ["run", "ruff", "format", "--check", "."],
        ["run", "ruff", "check", "."],
        ["run", "mypy", "."],
    ):
        assert argvs.count(command) == 1
    assert len({call["TMPDIR"] for call in calls}) == len(calls)
    assert not any(Path(call["TMPDIR"]).exists() for call in calls)
    assert all(call["CHIEF_REQUIRE_SANDBOX"] == "1" for call in calls)
    assert os.access(SCRIPT, os.X_OK)


def test_new_folders_and_files_are_picked_up(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    (repo / "scripts").mkdir(parents=True)
    script = repo / "scripts" / "check.sh"
    shutil.copy2(SCRIPT, script)
    for rel in NEW_TESTS:
        (repo / rel).parent.mkdir(parents=True, exist_ok=True)
        (repo / rel).touch()
    env = _env(tmp_path / "env")

    result = _run(script, env)
    assert result.returncode == 0, result.stdout + result.stderr
    calls = _calls(env)

    pytest_calls = [c for c in calls if _is_pytest(c) and not _is_browser(c)]
    assert sorted(f for c in pytest_calls for f in _files(c)) == sorted(NEW_TESTS)
    # The boot and web folders are empty here: their groups must not run at all.
    assert all(_files(call) for call in pytest_calls)


def test_only_the_named_groups_run(tmp_path: Path) -> None:
    env = _env(tmp_path, PROBE_EXIT="3")
    result = _run(SCRIPT, env, "-j", "2", "web", "mypy")

    assert result.returncode == 0, result.stdout + result.stderr
    assert result.stdout.splitlines()[-1] == "check passed"
    pytest_call, mypy_call = sorted(_calls(env), key=lambda c: "mypy" in c["argv"])
    assert "tests/web/test_web.py" in _files(pytest_call)
    assert mypy_call["argv"] == ["run", "mypy", "."]


@pytest.mark.parametrize(
    ("results", "passes"),
    [
        ("success", True),
        ("failure", False),
        ("cancelled", False),
        ("skipped", False),
        ("success failure", False),
        ("failure success", False),
        ("", False),
    ],
)
def test_the_ci_gate_passes_only_when_every_job_succeeded(
    results: str, passes: bool
) -> None:
    (gate_id,) = (
        key for key, job in CI_JOBS.items() if job["name"] == "pytest + ruff + mypy"
    )
    gate = CI_JOBS[gate_id]
    # Without always(), a failed job leaves the gate skipped, which reads as passed.
    assert gate["if"] == "always()"
    assert {gate_id, *gate["needs"]} == set(CI_JOBS)
    (step,) = gate["steps"]
    assert step["env"] == {"RESULTS": "${{ join(needs.*.result, ' ') }}"}

    ran = subprocess.run(
        ["/bin/bash", "-e", "-c", step["run"]],
        env={**os.environ, "RESULTS": results},
        capture_output=True,
        check=False,
    )
    assert (ran.returncode == 0) is passes


def test_a_failing_group_fails_the_check(tmp_path: Path) -> None:
    env = _env(tmp_path, FAIL="mypy")
    result = _run(SCRIPT, env)

    assert result.returncode == 1
    assert "FAILED tests/x.py::test_y - boom" in result.stdout
    assert result.stdout.splitlines()[-1] == "check FAILED: mypy"
    run = _run_folder(env)
    assert (run / "mypy.log").exists()
    assert [p.name for p in run.iterdir() if p.is_dir()] == []


def test_a_pytest_that_dies_without_a_summary_shows_the_end_of_its_log(
    tmp_path: Path,
) -> None:
    env = _env(tmp_path, DIE="tests/web/test_web.py", FAIL="tests/test_dispatch.py")
    result = _run(SCRIPT, env, "web", "top")

    assert result.returncode == 1
    lines = result.stdout.splitlines()
    assert "web exit 142: line 30" in lines
    said = lines.index("web died without a test summary; the end of its log:")
    assert lines[said + 1 : said + 21] == [f"line {n}" for n in range(11, 31)]
    # The other failed too, but its summary and FAILED line already say how.
    assert "top died" not in result.stdout
    assert lines[-1] == "check FAILED: web top"


def test_skipped_browser_tests_are_named(tmp_path: Path) -> None:
    env = _env(tmp_path, PROBE_EXIT="3")
    result = _run(SCRIPT, env)

    assert result.returncode == 0, result.stdout + result.stderr
    assert not any(_is_browser(call) for call in _calls(env))
    assert result.stdout.splitlines()[-1] == (
        "check passed; browser tests skipped: no browser installed"
    )


def test_browser_runs_every_browser_test_in_one_group(tmp_path: Path) -> None:
    env = _env(tmp_path)
    result = _run(SCRIPT, env, "browser")

    assert result.returncode == 0, result.stdout + result.stderr
    (call,) = _calls(env)
    # No file: pytest collects the marked tests itself.
    assert _is_browser(call) and not _files(call)


def test_a_required_browser_that_is_missing_is_not_skipped(tmp_path: Path) -> None:
    env = _env(tmp_path, PROBE_EXIT="3", CHIEF_REQUIRE_BROWSER="1", FAIL="browser")
    result = _run(SCRIPT, env, "browser1")

    assert result.returncode == 1
    assert result.stdout.splitlines()[-1] == "check FAILED: browser1"


@pytest.mark.parametrize("marked_by", ["an import", "a conftest"])
def test_a_browser_mark_not_written_in_its_file_stops_the_run(
    pytester: pytest.Pytester, monkeypatch: pytest.MonkeyPatch, marked_by: str
) -> None:
    monkeypatch.setenv("PYTHONPATH", str(REPO))
    pytester.makeconftest("from tests.conftest import pytest_collection_modifyitems")
    test = "def test_a() -> None: pass"
    if marked_by == "an import":
        pytester.makepyfile(marks=f"import pytest\npytestmark = pytest.{BROWSER_MARK}")
        path = pytester.makepyfile(test_sneaky=f"from marks import pytestmark\n{test}")
    else:
        folder = pytester.mkdir("sub")
        (folder / "conftest.py").write_text(
            "def pytest_collection_modifyitems(items):\n"
            "    for item in items:\n"
            "        item.add_marker('browser')\n"
        )
        path = folder / "test_sneaky.py"
        path.write_text(test)

    # One file, and the marked test deselected, as in a plain run.
    result = pytester.runpytest_subprocess("-m", "not browser", path)

    assert result.ret == pytest.ExitCode.USAGE_ERROR
    result.stderr.fnmatch_lines([f"*write pytest.{BROWSER_MARK} in*test_sneaky.py*"])


@pytest.mark.parametrize(
    "args",
    [["-j", "0"], ["-j", "00"], ["-j", "x"], ["extra"], ["web", "extra"], ["web mypy"]],
)
def test_bad_arguments_print_usage_and_exit_two(
    tmp_path: Path, args: list[str]
) -> None:
    env = _env(tmp_path)
    result = _run(SCRIPT, env, *args)

    assert result.returncode == 2
    assert "usage" in result.stderr
    assert _calls(env) == []


@pytest.mark.timeout(90)
def test_jobs_limits_how_many_run_at_once(tmp_path: Path) -> None:
    env = _env(tmp_path, TRACK="1")
    result = _run(SCRIPT, env, "-j", "1")

    assert result.returncode == 0, result.stdout + result.stderr
    assert max(call["running"] for call in _calls(env)) == 1


def test_stopping_the_script_stops_only_what_it_started(tmp_path: Path) -> None:
    env = _env(tmp_path, HANG="1")
    calls = Path(env["CALLS"])
    bystander = subprocess.Popen(["sleep", "300"])
    with (tmp_path / "script.out").open("w") as output:
        script = subprocess.Popen(
            ["/bin/bash", str(SCRIPT), "-j", "20"],
            env=env,
            stdout=output,
            stderr=subprocess.STDOUT,
        )
    try:
        _wait_until(lambda: len(list(calls.glob("*.pid"))) == REAL_GROUPS)
        script.send_signal(signal.SIGTERM)
        assert script.wait(timeout=60) == 143

        pids = _recorded_pids(calls)
        _wait_until(lambda: not any(_alive(pid) for pid in pids))
        assert _alive(bystander.pid)
        run = _run_folder(env)
        assert [p.name for p in run.iterdir() if p.is_dir()] == []
    finally:
        bystander.kill()
        bystander.wait()
        script.kill()
        for pid in _recorded_pids(calls):
            _kill_quietly(pid)


def _old_run(env: dict[str, str], name: str, *running: object) -> Path:
    """A run folder as a stopped script leaves it: a log, a group, its marker."""
    run = Path(env["TMPDIR"]) / f"chief-check.{name}"
    (run / "boot" / "p").mkdir(parents=True)
    (run / "boot.log").touch()
    if running:
        (run / "running").write_text("".join(f"{line}\n" for line in running))
    return run


def test_a_killed_runs_folders_are_cleared_once_nothing_of_it_runs(
    tmp_path: Path,
) -> None:
    env = _env(tmp_path, HANG="1")
    calls = Path(env["CALLS"])
    with (tmp_path / "script.out").open("w") as output:
        script = subprocess.Popen(
            ["/bin/bash", str(SCRIPT), "-j", "20"],
            env=env,
            stdout=output,
            stderr=subprocess.STDOUT,
            start_new_session=True,
        )
    next_env = {k: v for k, v in env.items() if k != "HANG"}
    try:
        _wait_until(lambda: len(list(calls.glob("*.pid"))) == REAL_GROUPS)
        killed = _run_folder(env)
        script.kill()
        script.wait()
        assert _run(SCRIPT, next_env).returncode == 0
        assert (killed / "boot1").is_dir()  # its pytest still runs in there

        os.killpg(script.pid, signal.SIGKILL)
        _wait_until(lambda: not any(_alive(int(p.stem)) for p in calls.glob("*.json")))
        assert _run(SCRIPT, next_env).returncode == 0
        assert [p.name for p in killed.iterdir() if p.is_dir()] == []
        assert (killed / "boot1.log").exists()
    finally:
        with suppress(ProcessLookupError):
            os.killpg(script.pid, signal.SIGKILL)
        for pid in _recorded_pids(calls):
            _kill_quietly(pid)


def test_only_a_killed_runs_folders_are_cleared(tmp_path: Path) -> None:
    env = _env(tmp_path)
    assert _run(SCRIPT, env).returncode == 0
    finished = _run_folder(env)
    assert not (finished / "running").exists()

    probe = 'uname -n; readlink /proc/self/ns/pid 2>/dev/null; sh -c "echo $$"'
    lines = subprocess.run(
        ["/bin/bash", "-c", probe], capture_output=True, text=True, check=True
    ).stdout.splitlines()
    machine, gone = " ".join(lines[:-1]), lines[-1]
    here = machine if len(lines) > 2 else f"{machine} "
    killed = _old_run(env, "killed", gone, here)
    spared = [
        _old_run(env, "unmarked"),
        _old_run(env, "garbled", "x", here),
        _old_run(env, "running", os.getpid(), here),
        _old_run(env, "elsewhere", gone, "another-machine pid:[1]"),
    ]
    outside = tmp_path / "outside"
    (outside / "kept").mkdir(parents=True)
    (killed / "link").symlink_to(outside)
    linked = Path(env["TMPDIR"]) / "chief-check.link"
    linked.symlink_to(spared[0])

    assert _run(SCRIPT, env).returncode == 0
    assert not (killed / "boot").exists() and (killed / "boot.log").exists()
    assert all((run / "boot" / "p").is_dir() for run in spared)
    assert (outside / "kept").is_dir()


@pytest.mark.parametrize("df", [GNU_LOW_DF, MACOS_LOW_DF])
def test_too_few_free_files_stops_before_anything_runs(tmp_path: Path, df: str) -> None:
    env = _env(tmp_path, df=df)
    result = _run(SCRIPT, env)

    assert result.returncode != 0
    assert "too few free files" in result.stderr
    assert _calls(env) == []


def test_filesystems_without_inode_counts_still_run(tmp_path: Path) -> None:
    env = _env(tmp_path, df=NO_INODE_COUNTS_DF)
    result = _run(SCRIPT, env)

    assert result.returncode == 0, result.stdout + result.stderr
    assert _calls(env)
