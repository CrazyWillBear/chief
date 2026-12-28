"""How chief spawns git."""

import os
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from chief.gitrun import GitClosedError, GitOutputError, GitRuns, run_git


def test_a_wrapped_git_is_cut_off_from_the_daemons_terminal() -> None:
    """A program a repo names must not reach what the owner types."""
    probe = "import os, sys; print(os.getsid(0) == os.getpid(), repr(sys.stdin.read()))"
    typed, keyboard = os.pipe()
    os.write(keyboard, b"typed by the owner")
    os.close(keyboard)
    saved = os.dup(0)
    os.dup2(typed, 0)
    try:
        done = run_git(None, timeout=30, wrap=(sys.executable, "-c", probe))
    finally:
        os.dup2(saved, 0)
        os.close(saved)
        os.close(typed)
    assert done.stdout.strip() == "True ''"


@pytest.mark.parametrize("stream", ["stdout", "stderr"])
def test_a_git_that_floods_is_killed_at_the_limit(stream: str) -> None:
    flood = f"import sys\nwhile True: sys.{stream}.write('x' * 65536)"
    began = time.monotonic()
    with pytest.raises(GitOutputError):
        run_git(None, timeout=60, wrap=(sys.executable, "-c", flood), limit=1 << 20)
    assert time.monotonic() - began < 30


def test_a_limited_git_reports_as_an_unlimited_one_does() -> None:
    probe = (
        "import os, sys; print(os.getsid(0) == os.getpid(), repr(sys.stdin.read()));"
        "sys.stderr.buffer.write(b'bad \\xff'); sys.exit(3)"
    )
    done = run_git(None, timeout=30, wrap=(sys.executable, "-c", probe), limit=1000)
    assert (done.returncode, done.stdout.strip()) == (3, "True ''")
    assert done.stderr == "bad \ufffd"


def test_a_limited_git_still_times_out() -> None:
    # It lets go of its pipes, so only the wait for its exit can run out.
    probe = "import os, time; os.close(1); os.close(2); time.sleep(1000)"
    with pytest.raises(subprocess.TimeoutExpired):
        run_git(None, timeout=1, wrap=(sys.executable, "-c", probe), limit=1000)


def test_closing_kills_a_running_git_with_all_it_started(tmp_path: Path) -> None:
    began = tmp_path / "began"
    probe = (
        "import os, subprocess, sys; child = subprocess.Popen(['sleep', '1000']);"
        "open(sys.argv[1], 'w').write(f'{os.getpid()} '); child.wait()"
    )
    wrap = (sys.executable, "-c", probe, str(began))
    runs = GitRuns()
    with ThreadPoolExecutor() as pool:
        running = pool.submit(
            run_git, None, timeout=60, wrap=wrap, limit=1000, runs=runs
        )
        deadline = time.monotonic() + 20
        while not (began.exists() and began.read_text()):
            assert time.monotonic() < deadline
            time.sleep(0.02)
        runs.close()
        assert isinstance(running.exception(timeout=10), GitClosedError)
    group = int(began.read_text())
    with pytest.raises(ProcessLookupError):
        while time.monotonic() < deadline:  # init may take a moment to reap the child
            os.killpg(group, 0)
            time.sleep(0.02)


def test_no_git_starts_once_closed(tmp_path: Path) -> None:
    runs = GitRuns()
    runs.close()
    ran = tmp_path / "ran"
    wrap = (sys.executable, "-c", f"open({str(ran)!r}, 'w')")
    with pytest.raises(GitClosedError):
        run_git(None, timeout=30, wrap=wrap, limit=1000, runs=runs)
    assert not ran.exists()
