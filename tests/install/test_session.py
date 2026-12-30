"""How chief's desktop comes up on a Mac, and the check that says when it won't."""

import base64
import subprocess
from functools import partial
from pathlib import Path

import pytest

from chief.adapters.imessage import PROBLEM
from chief.handover import BOOT, DESKTOP, LOCK
from chief.install import units
from chief.install.account_ask import Answers, ask_auto_login, ask_password
from chief.install.identity import record_path
from chief.install.posture import read_posture
from chief.install.session import (
    Desktop,
    SessionPlan,
    auto_login_removal,
    auto_login_user,
    desktop_removal_steps,
    disk_encrypted,
    password_conflict,
    read_desktop,
    session_plan,
)
from chief.install.units import launchd_plist
from chief.install.wizard_io import WizardIO
from tests.install.fakes import FAKE_CHIEF_UID, FakeRunner, write_record

_AUTO_LOGIN = [
    "sudo sh -c umask 077; rm -f /etc/kcpassword; base64 -d > /etc/kcpassword",
    "sudo defaults write /Library/Preferences/com.apple.loginwindow autoLoginUser "
    "chief",
]


def _plan(desktop: Desktop | None, password: str | None = None) -> SessionPlan:
    """The plan of an owner who said yes to automatic login."""
    return session_plan(
        desktop=desktop, user="chief", owner="alice", password=password, auto_login=True
    )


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
    assert _plan(None) == SessionPlan()


def test_an_unencrypted_mac_logs_chief_in_by_itself() -> None:
    plan = _plan(Desktop(encrypted=False, sharing=True), password="hunter2")
    assert _commands(plan) == _AUTO_LOGIN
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
    """Unknown counts as encrypted. It logs chief in by itself like any other Mac."""
    desktop = Desktop(encrypted=encrypted, sharing_restricted=True)
    plan = _plan(desktop, password="hunter2")
    assert _commands(plan) == [
        "sudo launchctl enable system/com.apple.screensharing",
        "sudo launchctl bootstrap system "
        "/System/Library/LaunchDaemons/com.apple.screensharing.plist",
        "sudo dseditgroup -o edit -a chief -t user com.apple.access_screensharing",
        *_AUTO_LOGIN,
        "sysadminctl -secureTokenOn chief -password - "
        "-adminUser alice -adminPassword -",
        "sudo diskutil apfs updatePreboot /",
    ]
    # macOS asks for the owner's password itself, and either may fail.
    assert all(s.stdin is None and s.fallback for s in plan.steps[-2:])
    assert "logs chief in by itself" in plan.manual[0]
    assert "pick chief" in plan.manual[1]
    assert "Log in as yourself: chief" in plan.manual[1]


def test_what_a_mac_already_has_is_not_set_up_again() -> None:
    done = Desktop(True, auto_login="chief", unlocks_disk=True, sharing=True)
    assert _plan(done).steps == ()
    done = Desktop(False, auto_login="chief", sharing=True)
    assert _plan(done).steps == ()


def test_the_owner_is_told_what_gets_weaker() -> None:
    encrypted = " ".join(_plan(Desktop(encrypted=True), password="pw").weaker)
    assert "Screen Sharing is on for this whole Mac" in encrypted
    assert "chief's desktop is open on this Mac's own screen" in encrypted
    assert "only root can read it" in encrypted
    assert "chief's password unlocks this Mac's encrypted disk" in encrypted
    plain = " ".join(_plan(Desktop(encrypted=False), password="pw").weaker)
    assert "whoever takes the Mac can read it" in plain and "unlocks" not in plain


@pytest.mark.parametrize(("typed", "taken"), [("", False), ("n", False), ("y", True)])
def test_macos_logs_chief_in_by_itself_only_on_a_yes(typed: str, taken: bool) -> None:
    said: list[str] = []
    io = WizardIO(prompt=lambda _: typed, say=said.append)
    for before in (None, "alice", "chief"):
        said.clear()
        desktop = Desktop(encrypted=False, auto_login=before)
        assert ask_auto_login(io, "chief", desktop) is taken
        # What a no costs comes first.
        assert "can't use a browser or iMessage until its desktop is open" in said[0]
        assert any("logs alice in today" in s for s in said) is (before == "alice")
    said.clear()
    assert not ask_auto_login(io, "chief", None) and not said


@pytest.mark.parametrize("encrypted", [True, False, None])
def test_without_automatic_login_the_owner_opens_the_desktop(
    encrypted: bool | None,
) -> None:
    """And chief gets no right to unlock the disk: the owner does that anyway."""
    desktop = Desktop(encrypted=encrypted, auto_login="alice", sharing=True)
    plan = session_plan(desktop=desktop, user="chief", owner="alice")
    assert plan.steps == ()
    assert "log in to this Mac as yourself" in plan.manual[0]
    assert "Log in as yourself: chief" in plan.manual[0]
    assert "two small jobs go in your own login" in plan.weaker[1]
    assert not any("own screen" in line for line in plan.weaker)


def test_a_no_ends_the_automatic_login_an_earlier_yes_set_up() -> None:
    desktop = Desktop(encrypted=False, auto_login="chief", sharing=True)
    plan = session_plan(desktop=desktop, user="chief", owner="alice")
    assert plan.steps == (auto_login_removal("chief"),)


def test_the_macs_state_is_read_from_its_own_tools() -> None:
    encrypted = FakeRunner(
        stdout={
            "fdesetup": "FileVault is On.\n",
            "autoLoginUser": "chief\n",
            "-secureTokenStatus chief": "Secure token is ENABLED for user chief\n",
        },
        fails={"dscl": "no such group"},
    )
    assert read_desktop("chief", encrypted) == Desktop(True, "chief", True, True)
    plain = FakeRunner(
        stdout={"fdesetup": "FileVault is Off.\n", "autoLoginUser": "alice\n"},
        fails={"launchctl print": "no such service"},
    )
    assert read_desktop("chief", plain) == Desktop(
        False, auto_login="alice", sharing_restricted=True
    )


def test_an_account_named_for_automatic_login_needs_its_password_stored() -> None:
    """Without it the Mac stops at its login window."""
    named = {"autoLoginUser": "chief\n"}
    assert auto_login_user(FakeRunner(stdout=named)) == "chief"
    unstored = FakeRunner(stdout=named, fails={"/etc/kcpassword": "no such file"})
    assert auto_login_user(unstored) is None
    assert read_desktop("chief", unstored).auto_login is None


def _password(answers: Answers, desktop: Desktop | None, *typed: str) -> str | None:
    hidden = iter(typed)
    io = WizardIO(prompt_secret=lambda _: next(hidden), say=lambda _: None)
    return ask_password(
        io, answers, platform="darwin", desktop=desktop, auto_login=True
    )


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
    assert _password(answers, Desktop(True, auto_login="chief")) is None
    for encrypted in (True, False):
        assert _password(answers, Desktop(encrypted), "typo", "theirs") == "theirs"


# --- the boot check


@pytest.fixture(autouse=True)
def _no_system_job(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(units, "LAUNCHD_DAEMON", tmp_path / "absent.plist")


def _posture_runner(*, filevault: str, auto: str | None, session: bool) -> "FakeRunner":
    fails = {} if auto is not None else {"autoLoginUser": "does not exist"}
    if not session:
        fails["launchctl print"] = "could not find service"
    return FakeRunner(
        stdout={"fdesetup": filevault, "autoLoginUser": (auto or "") + "\n"},
        fails=fails,
    )


def test_posture_reads_the_three_facts() -> None:
    """An encrypted disk is no problem: chief is logged in once it is unlocked."""
    runner = _posture_runner(filevault="FileVault is On.\n", auto="chief", session=True)
    state = read_posture(platform="darwin", user="chief", uid=502, runner=runner)
    assert (state.encryption, state.auto_login, state.session) == (
        "on",
        "chief",
        "present",
    )
    assert state.summary() == "ok"
    assert ["launchctl", "print", "gui/502"] in runner.calls


@pytest.mark.parametrize(
    ("recorded", "warned"),
    [("auto_login=yes\n", True), ("auto_login=no\n", False), ("", False)],
    ids=["asked for", "declined", "an older record"],
)
def test_posture_catches_the_silent_auto_login_breakage(
    recorded: str, warned: bool
) -> None:
    """An OS update clears autoLoginUser, and nothing else says so."""
    record = write_record(record_path("darwin"), "chief", FAKE_CHIEF_UID)
    with record.open("a") as sealed:
        sealed.write(recorded)
    runner = _posture_runner(filevault="FileVault is Off.\n", auto=None, session=True)
    state = read_posture(platform="darwin", user="chief", uid=502, runner=runner)
    assert ("no longer logs chief in by itself" in state.summary()) is warned
    assert (state.summary() == "ok") is not warned


@pytest.mark.parametrize("both_jobs", [True, False])
def test_posture_says_how_to_open_a_closed_desktop(both_jobs: bool) -> None:
    """With no account record too, as on a Mac installed before there was one."""
    if both_jobs:
        plist = launchd_plist(
            launcher=Path("/c"),
            instance=Path("/i"),
            path_env="",
            user="chief",
            job=BOOT,
        )
        units.LAUNCHD_DAEMON.write_text(plist)
    runner = _posture_runner(filevault="FileVault is Off.\n", auto=None, session=False)
    state = read_posture(platform="darwin", user="chief", uid=502, runner=runner)
    (problem,) = state.problems()
    # With only the desktop's job, all of chief is off.
    assert ("can't use a browser or iMessage" in problem) is both_jobs
    assert ("chief is off until it is" in problem) is not both_jobs
    assert "Log in to this Mac as yourself" in problem
    assert "from another computer" in problem


def test_posture_says_what_is_missing_in_an_open_desktop(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("CHIEF_HOME", str(tmp_path))
    (tmp_path / "data/state").mkdir(parents=True)
    runner = _posture_runner(filevault="FileVault is Off.\n", auto=None, session=True)
    read = partial(
        read_posture, platform="darwin", user="chief", uid=502, runner=runner
    )
    (tmp_path / LOCK).write_text(BOOT)
    assert "chief isn't in it yet" in read().summary()
    (tmp_path / LOCK).write_text(DESKTOP)
    assert read().summary() == "ok"
    (tmp_path / "data/state" / PROBLEM).write_text("unable to open database file")
    assert "iMessage is off" in read().summary()
    assert "Full Disk Access" in read().summary()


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
    plist = partial(
        launchd_plist, launcher=tmp_path, instance=tmp_path, path_env="", user="chief"
    )
    monkeypatch.setattr(units, "LAUNCHD_DAEMON", job)
    job.write_text(plist(job=BOOT))
    assert units.mac_wants_desktop()
    job.write_text(plist())
    runner = FakeRunner()
    state = read_posture(platform="darwin", user="chief", uid=502, runner=runner)
    assert state.problems() == () and runner.calls == []


@pytest.mark.parametrize("was_set_up", [True, False])
def test_removing_the_desktop_setup_undoes_only_what_is_there(
    tmp_path: Path, was_set_up: bool
) -> None:
    """macOS keeps a deleted account's name in both places. Run for real, with
    stand-ins for the Mac's commands."""
    ran = tmp_path / "ran"
    stubs = {
        "defaults": f'[ "$1" = read ] || echo "defaults $*" >> {ran}\n'
        f"echo {'chief' if was_set_up else 'owner'}",
        "dseditgroup": f'[ "$2" != checkmember ] || exit {0 if was_set_up else 67}\n'
        f'echo "dseditgroup $*" >> {ran}',
    }
    for name, body in stubs.items():
        (tmp_path / name).write_text(f"#!/bin/sh\n{body}\n")
        (tmp_path / name).chmod(0o755)
    ran.touch()
    for step in desktop_removal_steps("chief"):
        env = {"PATH": f"{tmp_path}:/usr/bin:/bin"}
        assert subprocess.run(step.argv, env=env, check=False).returncode == 0
    assert ran.read_text().splitlines() == was_set_up * [
        "defaults delete /Library/Preferences/com.apple.loginwindow autoLoginUser",
        "dseditgroup -o edit -d chief -t user com.apple.access_screensharing",
    ]
