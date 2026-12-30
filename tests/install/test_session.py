"""How chief's desktop comes up on a Mac, and the check that says when it won't."""

import base64
import subprocess
from pathlib import Path

import pytest

from chief.install import posture
from chief.install.account_ask import Answers, ask_password
from chief.install.posture import ON, UNKNOWN, Posture, read_posture
from chief.install.session import (
    Desktop,
    SessionPlan,
    desktop_removal_steps,
    disk_encrypted,
    password_conflict,
    read_desktop,
    session_plan,
)
from chief.install.wizard_io import WizardIO
from tests.install.fakes import FakeRunner


def _plan(desktop: Desktop | None, password: str | None = None) -> SessionPlan:
    return session_plan(desktop=desktop, user="chief", owner="alice", password=password)


def _commands(plan: SessionPlan) -> list[str]:
    return [" ".join(step.command()) for step in plan.steps]


def test_filevault_state_is_read_with_one_probe() -> None:
    on = FakeRunner(stdout={"fdesetup": "FileVault is On.\n"})
    off = FakeRunner(stdout={"fdesetup": "FileVault is Off.\n"})
    assert disk_encrypted("darwin", on) is True
    assert disk_encrypted("darwin", off) is False
    assert disk_encrypted("darwin", FakeRunner(fails={"fdesetup": "boom"})) is None
    assert disk_encrypted("linux", on) is None
    assert not on.calls[1:]


def test_no_desktop_needs_no_steps() -> None:
    assert _plan(None) == SessionPlan((), ())


def test_an_unencrypted_mac_logs_chief_in_by_itself() -> None:
    plan = _plan(Desktop(encrypted=False, sharing=True), password="hunter2")
    assert _commands(plan) == [
        "sudo sh -c umask 077; rm -f /etc/kcpassword; base64 -d > /etc/kcpassword",
        "sudo defaults write /Library/Preferences/com.apple.loginwindow "
        "autoLoginUser chief",
    ]
    with pytest.raises(ValueError, match="needs chief's login password"):
        _plan(Desktop(encrypted=False))


@pytest.mark.parametrize("password", ["hunter2", "exactly12chr", "e2e-login-pass1"])
def test_the_stored_login_password_is_the_one_macos_reads_back(password: str) -> None:
    """The last one is the length a real Mac logged in with."""
    plan = _plan(Desktop(encrypted=False, sharing=True), password=password)
    stored = base64.b64decode(plan.steps[0].stdin or "")
    key = bytes.fromhex("7d895223d2bcddeaa3b91f")
    read = bytes(c ^ key[i % 11] for i, c in enumerate(stored))
    assert len(stored) % 12 == 0 and read.split(b"\0")[0] == password.encode()
    assert read.endswith(b"\0")


@pytest.mark.parametrize("encrypted", [True, None])
def test_an_encrypted_mac_lets_chief_unlock_the_disk(encrypted: bool | None) -> None:
    """Unknown counts as encrypted: automatic login there silently does nothing."""
    plan = _plan(Desktop(encrypted=encrypted, sharing_restricted=True))
    assert _commands(plan) == [
        "sudo launchctl enable system/com.apple.screensharing",
        "sudo launchctl bootstrap system "
        "/System/Library/LaunchDaemons/com.apple.screensharing.plist",
        "sudo dseditgroup -o edit -a chief -t user com.apple.access_screensharing",
        "sysadminctl -secureTokenOn chief -password - "
        "-adminUser alice -adminPassword -",
        "sudo diskutil apfs updatePreboot /",
    ]
    # macOS asks for the owner's password itself, and either may fail.
    assert all(s.stdin is None and s.fallback for s in plan.steps[-2:])
    assert "pick chief" in plan.manual[0] and "vnc://127.0.0.1" in plan.manual[0]


def test_what_a_mac_already_has_is_not_set_up_again() -> None:
    done = Desktop(encrypted=True, sharing=True, logs_in_alone=True)
    assert _plan(done).steps == ()
    done = Desktop(encrypted=False, sharing=True, logs_in_alone=True)
    assert _plan(done).steps == ()


def test_the_macs_state_is_read_from_its_own_tools() -> None:
    encrypted = FakeRunner(
        stdout={
            "fdesetup": "FileVault is On.\n",
            "-secureTokenStatus chief": "Secure token is ENABLED for user chief\n",
        },
        fails={"dscl": "no such group"},
    )
    assert read_desktop("chief", encrypted) == Desktop(True, True, False, True)
    plain = FakeRunner(
        stdout={"fdesetup": "FileVault is Off.\n", "autoLoginUser": "alice\n"},
        fails={"launchctl print": "no such service"},
    )
    assert read_desktop("chief", plain) == Desktop(False, False, True, False)


def _password(answers: Answers, desktop: Desktop | None, *typed: str) -> str | None:
    hidden = iter(typed)
    io = WizardIO(prompt_secret=lambda _: next(hidden), say=lambda _: None)
    return ask_password(io, answers, platform="darwin", desktop=desktop)


def test_automatic_login_refuses_a_password_matching_the_apple_id() -> None:
    assert password_conflict("same", "same") is not None
    assert password_conflict("login", "appleid") is None
    assert password_conflict("", "") is None
    answers = Answers("create", imessage=True)
    typed = ("same-one", "same-one", "same-one", "other-one", "other-one", "same-one")
    assert _password(answers, Desktop(encrypted=False), *typed) == "other-one"


def test_an_existing_accounts_password_is_asked_only_for_automatic_login(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A wrong one is asked again: it would stop the Mac at its login window."""
    monkeypatch.setattr(
        "chief.install.account_ask.password_works",
        lambda user, password: (user, password) == ("chief", "theirs"),
    )
    answers = Answers("existing", imessage=True)
    assert _password(answers, None) is None
    assert _password(answers, Desktop(encrypted=True)) is None
    assert _password(answers, Desktop(False, logs_in_alone=True)) is None
    assert _password(answers, Desktop(encrypted=False), "typo", "theirs") == "theirs"


# --- the boot check


@pytest.fixture(autouse=True)
def _no_system_job(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(posture, "LAUNCHD_DAEMON", tmp_path / "absent.plist")


def _posture_runner(*, filevault: str, auto: str | None, session: bool) -> "FakeRunner":
    fails = {} if auto is not None else {"autoLoginUser": "does not exist"}
    if not session:
        fails["launchctl print"] = "could not find service"
    return FakeRunner(
        stdout={"fdesetup": filevault, "autoLoginUser": (auto or "") + "\n"},
        fails=fails,
    )


def test_posture_reads_the_three_facts() -> None:
    runner = _posture_runner(filevault="FileVault is On.\n", auto=None, session=True)
    state = read_posture(platform="darwin", user="chief", uid=502, runner=runner)
    assert (state.encryption, state.auto_login, state.session) == (
        "on",
        "off",
        "present",
    )
    assert state.summary() == "ok"
    assert ["launchctl", "print", "gui/502"] in runner.calls


def test_posture_catches_the_silent_auto_login_breakage() -> None:
    """The whole reason the check exists: an OS update clears autoLoginUser,
    chief never comes back after the next reboot, and nothing says so."""
    runner = _posture_runner(filevault="FileVault is Off.\n", auto=None, session=False)
    state = read_posture(platform="darwin", user="chief", uid=502, runner=runner)
    problems = state.problems()
    assert any("not logged in to its desktop" in p for p in problems)
    assert any("automatic login is not set to chief" in p for p in problems)
    assert state.summary() != "ok"


def test_posture_flags_auto_login_that_an_encrypted_disk_will_ignore() -> None:
    runner = _posture_runner(filevault="FileVault is On.\n", auto="chief", session=True)
    state = read_posture(platform="darwin", user="chief", uid=502, runner=runner)
    assert any("macOS ignores it" in p for p in state.problems())


def test_posture_is_quiet_on_a_healthy_unencrypted_mac() -> None:
    runner = _posture_runner(
        filevault="FileVault is Off.\n", auto="chief", session=True
    )
    state = read_posture(platform="darwin", user="chief", uid=502, runner=runner)
    assert state.problems() == ()


def test_posture_on_linux_probes_nothing() -> None:
    runner = FakeRunner()
    state = read_posture(platform="linux", user="chief", uid=1000, runner=runner)
    assert (state.encryption, state.auto_login, state.session) == ("n/a",) * 3
    assert state.problems() == ()
    assert runner.calls == []


def test_a_mac_whose_chief_needs_no_desktop_has_nothing_to_lose(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    job = tmp_path / "daemon.plist"
    job.touch()
    monkeypatch.setattr(posture, "LAUNCHD_DAEMON", job)
    runner = FakeRunner()
    state = read_posture(platform="darwin", user="chief", uid=502, runner=runner)
    assert state.problems() == () and runner.calls == []


def test_an_unreadable_encryption_probe_still_flags_a_doomed_auto_login() -> None:
    """`disk_encrypted` returns None for unknown and every caller must treat
    that as encrypted — `problems()` was the one that stayed quiet."""
    unknown = Posture("chief", UNKNOWN, "chief", "present")
    assert any("macOS ignores it" in p for p in unknown.problems())
    assert unknown.problems() == Posture("chief", ON, "chief", "present").problems()


@pytest.mark.parametrize("was_set_up", [True, False])
def test_removing_the_desktop_setup_undoes_only_what_is_there(
    tmp_path: Path, was_set_up: bool
) -> None:
    """macOS keeps a deleted account's name in both places. Run for real, with
    stand-ins for the Mac's commands."""
    ran = tmp_path / "ran"
    stubs = {
        "defaults": f"echo {'chief' if was_set_up else 'owner'}",
        "dseditgroup": f'[ "$2" != checkmember ] || exit {0 if was_set_up else 67}\n'
        f'echo "dseditgroup $*" >> {ran}',
        "sysadminctl": f'echo "sysadminctl $*" >> {ran}',
    }
    for name, body in stubs.items():
        (tmp_path / name).write_text(f"#!/bin/sh\n{body}\n")
        (tmp_path / name).chmod(0o755)
    ran.touch()
    for step in desktop_removal_steps("chief"):
        env = {"PATH": f"{tmp_path}:/usr/bin:/bin"}
        assert subprocess.run(step.argv, env=env, check=False).returncode == 0
    assert ran.read_text().splitlines() == was_set_up * [
        "sysadminctl -autologin off",
        "dseditgroup -o edit -d chief -t user com.apple.access_screensharing",
    ]
