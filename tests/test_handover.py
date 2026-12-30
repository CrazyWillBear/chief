"""A Mac chief's two jobs take turns: never two at once, never none for long."""

import os
import signal
import subprocess
import sys
import time
from collections.abc import Callable, Iterator
from pathlib import Path

import pytest

from chief import handover
from chief.handover import (
    BOOT,
    DESKTOP,
    JOB_ENV,
    LOCK,
    WAITING,
    desktop_note,
    desktop_wants_chief,
    running_job,
    take_turn,
)
from chief.instance_lock import AlreadyRunning, acquire_instance_lock

#: Stands in for the daemon: takes its turn, says so, and gives way like the real one.
#: launchd's answer is whether the file "desktop" holds the pid of a live process.
JOB = """
import asyncio, os, sys
from pathlib import Path
from chief import handover
from chief.restart.controller import RestartController
from chief.restart.give_way import GiveWay
from chief.restart.inflight import InflightLog

def runs():
    try:
        os.kill(int(Path("desktop").read_text()), 0)
    except (FileNotFoundError, ValueError, ProcessLookupError):
        return False
    return True

def again():
    os.execv(sys.executable, [sys.executable, *sys.argv])

handover.desktop_job_runs = runs
from chief.restart import give_way
give_way.POLL_SECONDS = 0.1
if os.environ["CHIEF_JOB"] == "desktop":
    Path("desktop").write_text(str(os.getpid()))
lock = handover.take_turn(Path("."), again)
with open("log", "a") as log:
    log.write(os.environ["CHIEF_JOB"] + "\\n")

async def main():
    if handover.desktop_closed():
        GiveWay(
            RestartController(again),
            InflightLog(Path("data")),
            Path("."),
            lambda: False,
        ).start()
    await asyncio.sleep(60)

asyncio.run(main())
"""


@pytest.fixture
def start(tmp_path: Path) -> Iterator[Callable[[str], "subprocess.Popen[bytes]"]]:
    """Start one of the two jobs as a real process in ``tmp_path``."""
    (tmp_path / "job.py").write_text(JOB)
    started: list[subprocess.Popen[bytes]] = []

    def job(name: str) -> "subprocess.Popen[bytes]":
        env = {**os.environ, JOB_ENV: name}
        started.append(
            subprocess.Popen([sys.executable, "job.py"], cwd=tmp_path, env=env)
        )
        return started[-1]

    yield job
    for process in started:
        process.kill()
        process.wait()


def _until(happened: Callable[[], bool]) -> None:
    deadline = time.monotonic() + 15
    while not happened():
        assert time.monotonic() < deadline, "it never happened"
        time.sleep(0.02)


def test_the_desktops_job_takes_over_and_the_first_one_comes_back(
    tmp_path: Path, start: Callable[[str], "subprocess.Popen[bytes]"]
) -> None:
    def ran() -> list[str]:
        log = tmp_path / "log"
        return log.read_text().split() if log.exists() else []

    first = start(BOOT)
    _until(lambda: ran() == [BOOT])
    desktop = start(DESKTOP)
    _until(lambda: ran() == [BOOT, DESKTOP])
    assert running_job(tmp_path) == DESKTOP
    assert first.poll() is None  # it waits in the same process launchd watches
    desktop.send_signal(signal.SIGKILL)
    desktop.wait()
    _until(lambda: ran() == [BOOT, DESKTOP, BOOT])
    start(DESKTOP)
    _until(lambda: ran() == [BOOT, DESKTOP, BOOT, DESKTOP])
    assert running_job(tmp_path) == DESKTOP
    first.send_signal(signal.SIGKILL)  # the lock is not its to lose
    first.wait()
    start(BOOT)
    time.sleep(1)
    assert ran()[-1] == DESKTOP and len(ran()) == 4


def test_a_chief_with_one_job_refuses_instead_of_waiting(tmp_path: Path) -> None:
    held = acquire_instance_lock(tmp_path / LOCK)
    with pytest.raises(AlreadyRunning):
        take_turn(tmp_path, lambda: pytest.fail("restarted"))
    held.close()
    take_turn(tmp_path, lambda: pytest.fail("restarted")).close()


@pytest.mark.parametrize(
    ("job", "desktop_runs", "warned"),
    [(DESKTOP, True, True), (BOOT, False, True), (BOOT, True, False)],
)
def test_a_wait_that_should_have_ended_is_logged(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    job: str,
    desktop_runs: bool,
    warned: bool,
) -> None:
    """Something else may hold the lock, and then nobody runs chief."""
    monkeypatch.setenv(JOB_ENV, job)
    monkeypatch.setattr(handover, "desktop_job_runs", lambda: desktop_runs)
    monkeypatch.setattr(handover, "_LONG_WAIT_SECONDS", 0.05)
    held = acquire_instance_lock(tmp_path / LOCK)
    pauses: list[float] = []

    def pause(seconds: float) -> None:
        pauses.append(seconds)
        time.sleep(0.03)
        if len(pauses) == 5:
            monkeypatch.setattr(handover, "desktop_job_runs", lambda: False)
            held.close()

    take_turn(tmp_path, lambda: None, sleep=pause).close()
    assert ("still waits" in caplog.text) is warned


def test_waiting_opens_nothing_that_is_already_there(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv(JOB_ENV, DESKTOP)
    monkeypatch.setattr(handover, "desktop_job_runs", lambda: True)
    (tmp_path / WAITING).parent.mkdir(parents=True)
    (tmp_path / WAITING).symlink_to(tmp_path / "made")
    held = acquire_instance_lock(tmp_path / LOCK)
    wants: list[bool] = []

    def pause(seconds: float) -> None:
        wants.append(desktop_wants_chief(tmp_path))
        held.close()

    take_turn(tmp_path, lambda: None, sleep=pause).close()
    assert wants == [True] and not (tmp_path / "made").exists()


def test_after_a_wait_the_code_is_loaded_again(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An update may have replaced it: the waiting job can be days old."""
    monkeypatch.setenv(JOB_ENV, DESKTOP)
    held = acquire_instance_lock(tmp_path / LOCK)
    restarts: list[bool] = []
    lock = take_turn(
        tmp_path, lambda: restarts.append(True), sleep=lambda _: held.close()
    )
    assert restarts == [True]
    lock.close()


def test_a_desktop_job_that_hangs_does_not_keep_chief_away(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Its job runs, but never takes the lock; nobody would run chief."""
    monkeypatch.setenv(JOB_ENV, BOOT)
    monkeypatch.setattr(handover, "desktop_job_runs", lambda: True)
    monkeypatch.setattr(handover, "_ASIDE_SECONDS", 0.05)

    class Restarted(Exception):
        """Stands in for the exec, which never returns."""

    def restart() -> None:
        raise Restarted

    with pytest.raises(Restarted):
        take_turn(tmp_path, restart, sleep=lambda _: time.sleep(0.02))
    # The restarted process doesn't begin to wait again.
    take_turn(tmp_path, lambda: pytest.fail("restarted twice")).close()
    assert running_job(tmp_path) == BOOT


def test_a_desktop_still_loading_does_not_want_chief_yet(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """On a busy Mac that took half a minute, with no chief at all."""
    monkeypatch.setattr(handover, "desktop_job_runs", lambda: True)
    assert not desktop_wants_chief(tmp_path)
    monkeypatch.setenv(JOB_ENV, DESKTOP)
    held = acquire_instance_lock(tmp_path / LOCK)
    wants: list[bool] = []

    def pause(seconds: float) -> None:
        wants.append(desktop_wants_chief(tmp_path))
        held.close()

    take_turn(tmp_path, lambda: None, sleep=pause).close()
    assert wants == [True]
    assert not desktop_wants_chief(tmp_path)  # it has its turn


def test_the_model_hears_of_a_closed_desktop_only(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    for job in ("", DESKTOP):
        monkeypatch.setenv(JOB_ENV, job)
        assert desktop_note() == ""
    monkeypatch.setenv(JOB_ENV, BOOT)
    assert "can't use a browser or iMessage" in desktop_note()
    assert "Texts to anyone else fail" in desktop_note()
