"""The autostart service: where it goes, who it runs as, and starting it."""

import os
import plistlib
import subprocess
import sys
from collections.abc import Sequence
from pathlib import Path
from typing import Any

import pytest

from chief.install import units
from chief.install.identity import record_path
from chief.install.service import ServiceManager
from chief.install.units import default_path_env, launchd_plist, systemd_unit
from tests.install.fakes import (
    FAKE_CHIEF_UID,
    FakeRunner,
    fake_passwd,
    write_record,
)

LAUNCHER = Path("/usr/local/bin/chief")
UID = os.getuid() + 1  # chief is never whoever runs the installer


@pytest.fixture(autouse=True)
def daemon_plist(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Move the system-level job file under tmp_path; it does not exist yet."""
    path = tmp_path / "LaunchDaemons" / "com.chief.daemon.plist"
    monkeypatch.setattr(units, "LAUNCHD_DAEMON", path)
    return path


def _manager(platform: str, runner: Any, **changes: Any) -> ServiceManager:
    settings: dict[str, Any] = {
        "platform": platform,
        "user": "chief",
        "uid": UID,
        "home": Path("/h/chief"),
        "runner": runner,
        "sleep": lambda seconds: None,
    }
    return ServiceManager(**(settings | changes))


class CopyingRunner(FakeRunner):
    """Also keeps the text of each file an ``install`` command puts in place."""

    def __init__(self, **scripted: Any) -> None:
        super().__init__(**scripted)
        self.placed: dict[str, str] = {}

    def __call__(self, argv: Sequence[str]) -> "subprocess.CompletedProcess[str]":
        if "install" in argv:
            source = Path(argv[-2])
            self.placed[argv[-1]] = source.read_text()
            # Chief reads it, so it can't be somewhere closed to other accounts.
            assert source.is_relative_to("/tmp")
            assert (
                source.stat().st_mode & 0o004 and source.parent.stat().st_mode & 0o001
            )
        return super().__call__(argv)


def test_the_definitions_run_the_launcher_as_chief() -> None:
    home, instance = Path("/h/chief"), Path("/h/chief/.chief")
    path_env = default_path_env(LAUNCHER, home)
    assert path_env.startswith("/usr/local/bin:/h/chief/.local/bin:")
    unit = systemd_unit(
        user="chief", launcher=LAUNCHER, instance=instance, path_env=path_env
    )
    assert "\nUser=chief\n" in unit
    assert f"ExecStart={LAUNCHER} run\n" in unit
    assert f"WorkingDirectory={instance}\n" in unit
    assert f'Environment="CHIEF_HOME={instance}"' in unit
    assert "WantedBy=multi-user.target" in unit
    plist = launchd_plist(
        launcher=LAUNCHER, instance=instance, path_env=path_env, user="chief"
    )
    job = plistlib.loads(plist.encode())
    assert job["Label"] == "com.chief.daemon"
    assert job["UserName"] == "chief"
    assert job["WorkingDirectory"] == str(instance)
    assert job["EnvironmentVariables"] == {
        "PATH": path_env,
        "CHIEF_HOME": str(instance),
        "CHIEF_LOG": str(instance / "data/chief.log"),
    }
    # The launcher opens it, as chief: launchd may do that as root.
    assert not any(key.startswith("Standard") for key in job)
    # Apple's bash runs the launcher: its Full Disk Access grant survives a
    # Homebrew upgrade, which renames the Cellar path of brew's bash or uv.
    assert job["ProgramArguments"] == ["/bin/bash", str(LAUNCHER), "run"]


def test_linux_gets_a_system_unit_and_starts_at_once() -> None:
    runner = CopyingRunner()
    assert _manager("linux", runner).install(launcher=LAUNCHER)
    unit = "/etc/systemd/system/chief.service"
    assert "User=chief" in runner.placed[unit]
    assert runner.ran[0].startswith("sudo install -m 0644 ")
    assert runner.ran[1:] == [
        "sudo systemctl daemon-reload",
        "sudo systemctl enable chief.service",
        "sudo systemctl restart chief.service",
    ]


def test_without_starting_it_is_left_for_the_next_boot() -> None:
    linux, mac = FakeRunner(), FakeRunner()
    assert not _manager("linux", linux).install(launcher=LAUNCHER, start=False)
    assert linux.ran[-1] == "sudo systemctl enable chief.service"
    assert not _manager("darwin", mac).install(launcher=LAUNCHER, start=False)
    assert not any("bootstrap" in command for command in mac.ran)


def test_a_mac_that_needs_no_desktop_gets_a_system_job(daemon_plist: Path) -> None:
    runner = CopyingRunner(fails={"launchctl print": "not loaded"})
    assert _manager("darwin", runner).install(launcher=LAUNCHER)
    job = plistlib.loads(runner.placed[str(daemon_plist)].encode())
    assert job["UserName"] == "chief"
    assert f"sudo launchctl bootstrap system {daemon_plist}" in runner.ran
    assert "sudo launchctl kickstart system/com.chief.daemon" in runner.ran
    # An earlier install that wanted the desktop left a job in chief's login.
    assert f"sudo -u chief rm -f {AGENT}" in runner.ran
    assert "CHIEF_JOB" not in job["EnvironmentVariables"]


def _job_of(runner: CopyingRunner, plist: Path | str) -> Any:
    return plistlib.loads(runner.placed[str(plist)].encode())


AGENT = "/h/chief/Library/LaunchAgents/com.chief.daemon.plist"


def test_a_mac_that_needs_the_desktop_gets_a_second_job_there(
    daemon_plist: Path,
) -> None:
    """The first starts at once; the other waits for chief to log in."""
    runner = CopyingRunner(fails={f"print gui/{UID}": "no such domain"})
    assert _manager("darwin", runner, desktop=True).install(launcher=LAUNCHER)
    boot, desktop = _job_of(runner, daemon_plist), _job_of(runner, AGENT)
    assert boot["UserName"] == "chief" and "UserName" not in desktop
    assert boot["EnvironmentVariables"]["CHIEF_JOB"] == "boot"
    assert desktop["EnvironmentVariables"]["CHIEF_JOB"] == "desktop"
    # Written as chief: root would follow a link chief planted on the way.
    assert all(c.startswith("sudo -u chief ") for c in runner.ran[:2])
    loaded = [c for c in runner.ran if "bootstrap" in c]
    assert loaded == [f"sudo launchctl bootstrap system {daemon_plist}"]


def test_the_desktops_job_stops_last_and_starts_first() -> None:
    """Else the other one would start chief in between, for nothing."""
    runner = CopyingRunner(fails={"print system/com": "gone", f"print gui/{UID}/": "x"})
    _manager("darwin", runner, desktop=True).install(launcher=LAUNCHER)
    order = [
        f"{c.split()[2]} {domain}"
        for c in runner.ran
        for domain in ("system", "gui")
        if c.split()[2] in ("bootout", "bootstrap") and f" {domain}" in c
    ]
    assert order == [
        "bootout system",
        "bootout gui",
        "bootstrap gui",
        "bootstrap system",
    ]


@pytest.mark.parametrize("start", [True, False], ids=["reloaded", "still loaded"])
def test_chiefs_older_command_goes_once_no_job_starts_it(start: bool) -> None:
    """A job of an older install runs it until launchd reads the new definition."""
    runner = CopyingRunner(fails={"launchctl print": "not loaded"})
    _manager("darwin", runner, desktop=True).install(launcher=LAUNCHER, start=start)
    old = [i for i, c in enumerate(runner.ran) if "/h/chief/.local/bin/chief" in c]
    assert bool(old) is start
    if start:
        assert old == [len(runner.ran) - 1]
        assert runner.ran[-1].startswith("sudo -H -u chief sh -c")


def test_the_state_needs_no_look_into_chiefs_home(daemon_plist: Path) -> None:
    runner = FakeRunner(stdout={"print system/": "state = running"})
    manager = _manager("darwin", runner, desktop=True)
    daemon_plist.parent.mkdir()
    daemon_plist.touch()
    assert manager.status() == "running"
    assert runner.ran == ["launchctl print system/com.chief.daemon"]


def test_an_install_with_only_the_desktops_job_reports_that_one(tmp_path: Path) -> None:
    """Every Mac's, until the installer runs again."""
    fails = {"print gui": "could not find service"}
    runner = FakeRunner(fails=fails)
    manager = _manager("darwin", runner, desktop=True, home=tmp_path)
    assert manager.status() == "not installed"
    agent = tmp_path / "Library/LaunchAgents/com.chief.daemon.plist"
    agent.parent.mkdir(parents=True)
    agent.touch()
    assert manager.status() == "stopped"
    assert runner.ran == [f"launchctl print gui/{UID}/com.chief.daemon"]
    fails.clear()
    assert manager.status() == "loaded"


def test_the_recorded_account_is_the_services_whoever_owns_this_clone(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake_passwd(monkeypatch, tmp_path, "chief")
    platform = "darwin" if sys.platform == "darwin" else "linux"
    write_record(record_path(platform), "chief", FAKE_CHIEF_UID)
    assert ServiceManager.detect().home == tmp_path / "chief"
    fake_passwd(monkeypatch, tmp_path)  # an uninstall stopped after deleting it
    gone = ServiceManager.detect()
    assert (gone.user, gone.uid, gone.desktop) == ("chief", FAKE_CHIEF_UID, False)


@pytest.mark.parametrize(
    ("platform", "expected"),
    [
        (
            "linux",
            [
                "sudo systemctl disable --now chief.service",
                "sudo rm -f /etc/systemd/system/chief.service",
                "sudo systemctl daemon-reload",
            ],
        ),
        (
            "darwin",
            [
                "sudo launchctl bootout system/com.chief.daemon",
                "sudo launchctl print system/com.chief.daemon",
                f"sudo launchctl bootout gui/{UID}/com.chief.daemon",
                f"sudo launchctl print gui/{UID}/com.chief.daemon",
                "sudo -u chief rm -f "
                "/h/chief/Library/LaunchAgents/com.chief.daemon.plist",
                "sudo rm -f DAEMON",
            ],
        ),
    ],
)
def test_uninstalling_stops_it_and_removes_the_definition(
    platform: str, expected: list[str], daemon_plist: Path
) -> None:
    runner = FakeRunner(fails={"launchctl print": "no such service"})
    _manager(platform, runner, desktop=platform == "darwin").uninstall()
    assert [c.replace(str(daemon_plist), "DAEMON") for c in runner.ran] == expected


class ScriptedRunner:
    """Per-command return codes in order; the last one repeats."""

    def __init__(self, codes: dict[str, list[int]]) -> None:
        self.calls: list[str] = []
        self._codes = codes

    def __call__(self, argv: Sequence[str]) -> "subprocess.CompletedProcess[str]":
        joined = " ".join(argv)
        self.calls.append(joined)
        for key, codes in self._codes.items():
            if key in joined:
                code = codes.pop(0) if len(codes) > 1 else codes[0]
                return subprocess.CompletedProcess(list(argv), code, "", "err 5")
        return subprocess.CompletedProcess(list(argv), 0, "", "")


JOB = "print system/com.chief.daemon"


def test_a_mac_reinstall_waits_for_bootout_before_bootstrapping() -> None:
    """`bootout` returns while the old job drains; bootstrapping in that window
    fails with 5: Input/output error and leaves chief down (seen for real)."""
    runner = ScriptedRunner({JOB: [0, 0, 113]})
    _manager("darwin", runner).install(launcher=LAUNCHER)
    prints = [i for i, c in enumerate(runner.calls) if JOB in c]
    boot = next(i for i, c in enumerate(runner.calls) if "bootstrap" in c)
    assert len(prints) == 3 and boot > prints[-1]
    assert "kickstart" in runner.calls[-2]


def test_a_mac_reinstall_retries_a_transient_bootstrap_failure() -> None:
    runner = ScriptedRunner({JOB: [113], "bootstrap": [5, 5, 0]})
    _manager("darwin", runner).install(launcher=LAUNCHER)
    assert sum("bootstrap" in c for c in runner.calls) == 3
    assert "kickstart" in runner.calls[-2]


def test_a_mac_reinstall_still_fails_loud_when_bootstrap_never_works() -> None:
    runner = ScriptedRunner({JOB: [113], "bootstrap": [5]})
    with pytest.raises(RuntimeError, match="bootstrap"):
        _manager("darwin", runner).install(launcher=LAUNCHER)
