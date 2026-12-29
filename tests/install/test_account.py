"""Chief's own account: the plan, the questions, the setup and the boot check."""

import getpass
import grp
import os
import subprocess
from pathlib import Path
from typing import Any

import pytest

from chief.entrypoint import refuse_wrong_account
from chief.install import account_setup, identity
from chief.install.account import account_plan
from chief.install.account_ask import ask, unusable_reason
from chief.install.account_setup import Setup, setup_account
from chief.install.account_steps import Step
from chief.install.identity import admin_reason, boot_refusal, chief_account
from chief.install.wizard_io import WizardIO
from tests.install.fakes import (
    FAKE_CHIEF_UID,
    FakeRunner,
    RecordingRunner,
    fake_passwd,
    write_record,
)

ME = getpass.getuser()


def test_the_mac_plan_is_pinned() -> None:
    plan = account_plan(
        platform="darwin", owner="owner", password="hunter2", email="c@l"
    )
    assert [" ".join(step.command()) for step in (*plan.account, *plan.rest)] == [
        "sudo sysadminctl -addUser chief -fullName chief -home /Users/chief "
        "-shell /bin/zsh -password -",
        "sudo dseditgroup -o create chief",
        "sudo dseditgroup -o edit -a chief -t user chief",
        "sudo dseditgroup -o edit -a owner -t user chief",
        "sudo chown -R chief:chief /opt/chief",
        "sudo chmod -R u+rwX,go+rX,go-w /opt/chief",
        "sudo -H -u chief git config --global user.name chief",
        "sudo -H -u chief git config --global user.email c@l",
    ]


def test_the_linux_plan_is_pinned() -> None:
    plan = account_plan(platform="linux", owner="owner", email="c@l")
    assert [" ".join(step.command()) for step in (*plan.account, *plan.rest)] == [
        "sudo useradd --create-home --home-dir /home/chief --shell /bin/bash chief",
        "sudo groupadd --force chief",
        "sudo usermod -aG chief chief",
        "sudo usermod -aG chief owner",
        "sudo chown -R chief:chief /opt/chief",
        "sudo chmod -R u+rwX,go+rX,go-w /opt/chief",
        "sudo -H -u chief git config --global user.name chief",
        "sudo -H -u chief git config --global user.email c@l",
    ]


def test_the_account_password_never_reaches_an_argv() -> None:
    """A pinned argv is printed, logged and diffed; the password rides stdin."""
    plan = account_plan(platform="darwin", owner="owner", password="hunter2")
    assert not any("hunter2" in arg for s in plan.account for arg in s.command())
    assert any(s.stdin and "hunter2" in s.stdin for s in plan.account)


def test_an_existing_account_skips_creation_but_keeps_the_rest() -> None:
    plan = account_plan(platform="linux", owner="owner", create=False)
    assert "useradd" not in " ".join(plan.account[0].argv)
    assert plan.rest


def test_a_group_that_exists_is_not_made_again() -> None:
    """macOS stops to ask about overwriting it."""
    plan = account_plan(
        platform="darwin", owner="o", password="hunter2", create_group=False
    )
    assert not any("create" in step.argv for step in plan.account)


def test_a_tree_chief_already_owns_gets_no_recursive_root_pass() -> None:
    """Chief could plant a hard link or symlink for root's -R pass to hit (#323)."""
    plan = account_plan(platform="linux", owner="owner", create=False, take_tree=False)
    assert not any("-R" in step.argv for step in (*plan.account, *plan.rest))


def test_the_plan_rejects_bad_input() -> None:
    with pytest.raises(ValueError, match="unsupported platform"):
        account_plan(platform="plan9", owner="owner", password="x")
    with pytest.raises(ValueError, match="needs a password"):
        account_plan(platform="darwin", owner="owner")


# --- which accounts chief may have


def _groups(monkeypatch: pytest.MonkeyPatch, *names: str) -> None:
    """Put every account in exactly these groups."""
    gids = {7000 + n: name for n, name in enumerate(names)}
    monkeypatch.setattr(os, "getgrouplist", lambda user, gid: list(gids))

    def getgrgid(gid: int) -> grp.struct_group:
        return grp.struct_group((gids[gid], "x", gid, []))

    monkeypatch.setattr(grp, "getgrgid", getgrgid)


@pytest.mark.parametrize("group", ["admin", "sudo", "wheel"])
def test_an_admin_account_is_never_chiefs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, group: str
) -> None:
    fake_passwd(monkeypatch, tmp_path, "bob")
    _groups(monkeypatch, "staff", group)
    reason = admin_reason("bob")
    assert reason is not None and group in reason


def test_an_ordinary_account_is_fine_but_root_and_the_owner_are_not(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake_passwd(monkeypatch, tmp_path, "bob")
    _groups(monkeypatch, "staff")
    assert unusable_reason("bob", owner="alice") is None
    assert "your own account" in (unusable_reason("bob", owner="bob") or "")
    assert "root" in (unusable_reason("root", owner="alice") or "")


def test_the_boot_refuses_any_account_but_the_recorded_one(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, record: Path
) -> None:
    _groups(monkeypatch, "staff")
    write_record(record, ME, os.getuid())
    assert boot_refusal("linux", {}) is None
    fake_passwd(monkeypatch, tmp_path, "botty")
    write_record(record, "botty", FAKE_CHIEF_UID)
    refusal = boot_refusal("linux", {})
    assert refusal is not None and "botty" in refusal and "CHIEF_DEV" in refusal


def test_with_no_record_only_an_ordinary_account_boots(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A box set up before the record existed has none, and must keep booting."""
    _groups(monkeypatch, "staff")
    assert boot_refusal("linux", {}) is None
    _groups(monkeypatch, "staff", "sudo")
    assert boot_refusal("linux", {}) is not None


def test_a_developer_can_run_chief_as_themselves(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _groups(monkeypatch, "sudo")
    assert boot_refusal("linux", {"CHIEF_DEV": "1"}) is None
    assert boot_refusal("linux", {"CHIEF_DEV": "0"}) is not None


def test_the_daemon_stops_when_the_account_is_refused(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    refuse_wrong_account()  # CHIEF_DEV=1, as every test runs
    monkeypatch.delenv("CHIEF_DEV")
    _groups(monkeypatch, "sudo")
    with pytest.raises(SystemExit):
        refuse_wrong_account()


def test_the_record_names_the_account(record: Path) -> None:
    assert chief_account(record) is None
    write_record(record, ME, os.getuid())
    assert chief_account(record) == (ME, os.getuid())


# --- the questions


def _io(
    *replies: str, secrets: tuple[str, ...] = ("hunter22", "hunter22")
) -> tuple[WizardIO, list[str]]:
    said: list[str] = []
    prompts, hidden = iter(replies), iter(secrets)
    return WizardIO(
        prompt=lambda _: next(prompts),
        prompt_secret=lambda _: next(hidden),
        say=said.append,
    ), said


def test_the_account_name_must_be_one_chief_can_have(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """It goes straight into argv and is joined onto the home root, where an
    absolute name swallows the join whole: `Path("/Users") / "/etc"` is
    `/etc`, i.e. `sysadminctl -addUser … -home /etc`."""
    fake_passwd(monkeypatch, tmp_path, "alice", "chiefbot")
    _groups(monkeypatch, "staff")
    names = ("../etc", "chief bot", "nobody-here", "alice", "root", "chiefbot")
    io, said = _io("e", *names, "n", "", "")
    answers = ask(io, platform="linux", owner="alice", home=tmp_path)
    assert (answers.choice, answers.user) == ("existing", "chiefbot")
    assert any("no account called nobody-here" in line for line in said)
    assert any("alice is your own account" in line for line in said)
    assert any("root is root" in line for line in said)


def test_a_new_account_needs_a_name_nobody_has(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake_passwd(monkeypatch, tmp_path, "bob")
    io, _ = _io("", "bob", "", "", "", "")
    answers = ask(io, platform="linux", owner="alice", home=tmp_path)
    assert (answers.choice, answers.user, answers.browser) == ("create", "chief", True)


@pytest.mark.parametrize(("platform", "asked"), [("linux", False), ("darwin", True)])
def test_only_a_mac_is_asked_about_imessage(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, platform: str, asked: bool
) -> None:
    fake_passwd(monkeypatch, tmp_path)
    questions: list[str] = []

    def prompt(question: str) -> str:
        questions.append(question)
        return ""

    io = WizardIO(prompt=prompt, prompt_secret=prompt, say=lambda _: None)
    answers = ask(io, platform=platform, owner="alice", home=tmp_path)
    assert any("iMessage" in question for question in questions) is asked
    assert answers.imessage is asked


# --- the setup


@pytest.fixture
def machine(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A machine with no chief yet, whose checkout belongs to somebody else."""
    fake_passwd(monkeypatch, tmp_path)
    _groups(monkeypatch, "staff")
    monkeypatch.setattr(account_setup, "_group_exists", lambda group: False)
    monkeypatch.setattr(account_setup, "browser_steps", lambda *_: ((), None))
    tree = tmp_path / "tree"
    tree.mkdir()
    return tree


class Machine(RecordingRunner):
    """Runs the steps on paper: making the account makes it exist."""

    def __init__(
        self, monkeypatch: pytest.MonkeyPatch, home: Path, fail: str | None = None
    ) -> None:
        super().__init__(fail)
        self.sealed: list[str] = []
        self._monkeypatch, self._home = monkeypatch, home

    def __call__(self, step: Step) -> "subprocess.CompletedProcess[str]":
        result = super().__call__(step)
        if step.argv[0] in ("useradd", "sysadminctl") and result.returncode == 0:
            fake_passwd(self._monkeypatch, self._home, "chief")
        if step.argv[:2] == ("install", "-o"):
            self.sealed.append(Path(step.argv[-2]).read_text())
        return result


def _setup(tree: Path, io: WizardIO, runner: Any, **changes: Any) -> Setup:
    settings: dict[str, Any] = {
        "platform": "linux",
        "owner": "owner",
        "home": tree.parent,
        "io": io,
        "interactive": True,
        "tree": tree,
        "execute": runner,
        "probe": FakeRunner(stdout={"fdesetup": "FileVault is On.\n"}),
    }
    return setup_account(**(settings | changes))


def test_a_scripted_linux_install_makes_the_account(
    machine: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, record: Path
) -> None:
    runner = Machine(monkeypatch, tmp_path)
    io, _ = _io()
    report = tmp_path / "report"
    setup = _setup(machine, io, runner, interactive=False, report=report)
    assert (setup.mode, setup.user, setup.desktop) == ("create", "chief", False)
    assert report.read_text() == "user=chief\ndesktop=no\nimessage=no\n"
    # Sealed as root outside the tree, straight after the account exists.
    seal = f"sudo install -d -o root -m 0755 {record.parent}"
    assert runner.ran.index(seal) == 4
    assert runner.sealed == [f"mode=create\nuser=chief\nuid={FAKE_CHIEF_UID}\n"]


def test_a_scripted_mac_install_is_refused(machine: Path) -> None:
    runner = RecordingRunner()
    io, _ = _io()
    with pytest.raises(RuntimeError, match="in a terminal"):
        _setup(machine, io, runner, platform="darwin", interactive=False)
    assert runner.steps == []


def test_a_scripted_install_leaves_somebody_elses_chief_account_alone(
    machine: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake_passwd(monkeypatch, tmp_path, "chief")
    runner = RecordingRunner()
    io, _ = _io()
    with pytest.raises(RuntimeError, match="already has an account called chief"):
        _setup(machine, io, runner, interactive=False)
    assert runner.steps == []


def test_declining_ends_the_install_with_nothing_changed(machine: Path) -> None:
    runner = RecordingRunner()
    io, _ = _io("c", "", "n", "", "", "n")
    with pytest.raises(RuntimeError, match="nothing was changed"):
        _setup(machine, io, runner)
    assert runner.steps == []


@pytest.mark.parametrize("interactive", [True, False])
def test_a_rerun_keeps_the_account_and_the_tree(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, record: Path, interactive: bool
) -> None:
    fake_passwd(monkeypatch, tmp_path, "chief")
    _groups(monkeypatch, "staff")
    monkeypatch.setattr(account_setup, "tree_owner", lambda tree: ("chief", 1))
    write_record(record, "chief", FAKE_CHIEF_UID)
    runner = Machine(monkeypatch, tmp_path)
    io, _ = _io("n", "", "", "")
    setup = _setup(tmp_path, io, runner, interactive=interactive)
    assert (setup.mode, setup.user) == ("existing", "chief")
    assert not any("useradd" in c or " -R " in c for c in runner.ran)
    assert setup.home == tmp_path / "chief"


def test_a_recorded_account_that_became_an_admin_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, record: Path
) -> None:
    fake_passwd(monkeypatch, tmp_path, "chief")
    _groups(monkeypatch, "sudo")
    write_record(record, "chief", FAKE_CHIEF_UID)
    io, _ = _io()
    with pytest.raises(RuntimeError, match="is an admin"):
        _setup(tmp_path, io, RecordingRunner(), interactive=False)


def test_a_failed_step_stops_the_run_rather_than_half_building(
    machine: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    runner = Machine(monkeypatch, tmp_path, fail="chown -R")
    io, _ = _io()
    with pytest.raises(RuntimeError, match="chown -R .* failed"):
        _setup(machine, io, runner, interactive=False)
    assert "chown" in runner.ran[-1]
    assert runner.sealed  # a second run, or an uninstall, knows the account


def test_an_account_that_was_not_made_is_never_recorded(machine: Path) -> None:
    """Without a uid the record could not be checked later."""
    runner = RecordingRunner()  # says useradd worked, but no account appears
    io, _ = _io()
    with pytest.raises(RuntimeError, match="no such user"):
        _setup(machine, io, runner, interactive=False)
    assert not any("install" in command for command in runner.ran)


def test_the_printed_plan_and_a_failure_quote_paths_with_spaces(
    machine: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The owner approves the plan as printed, and may paste a failed line to
    retry it: `/Library/Application Support` unquoted is a different command."""
    runner = Machine(monkeypatch, tmp_path, fail="install -d")
    io, said = _io("c", "", "n", "n", "", "", "")
    with pytest.raises(RuntimeError) as failed:
        _setup(machine, io, runner, platform="darwin")
    quoted = f"'{tmp_path / 'Application Support'}'"
    assert any(f"sudo install -d -o root -m 0755 {quoted}" in line for line in said)
    assert quoted in str(failed.value)
    assert not any("hunter22" in line for line in said)


@pytest.mark.parametrize(
    ("browser", "imessage", "desktop"),
    [("y", "n", True), ("n", "y", True), ("n", "n", False)],
)
def test_a_mac_needs_chiefs_desktop_for_either_a_browser_or_imessage(
    machine: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    browser: str,
    imessage: str,
    desktop: bool,
) -> None:
    runner = Machine(monkeypatch, tmp_path)
    io, _ = _io("c", "", browser, imessage, "", "", "")
    setup = _setup(machine, io, runner, platform="darwin")
    assert setup.desktop is desktop
    assert any("-secureTokenOn" in command for command in runner.ran) is desktop


def test_a_step_with_a_fallback_does_not_end_the_install(
    machine: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    runner = Machine(monkeypatch, tmp_path, fail="-secureTokenOn")
    io, said = _io("c", "", "n", "y", "", "", "")
    setup = _setup(machine, io, runner, platform="darwin")
    assert setup.desktop
    assert any("failed (1). Instead: after a reboot" in line for line in said)


def test_an_existing_accounts_real_home_is_read_not_guessed() -> None:
    """The service is placed by it, and a wrong one loads nowhere. `root` is the
    discriminator: its home is never the default one."""
    assert identity.account_home("root") not in (
        Path("/home/root"),
        Path("/Users/root"),
    )
