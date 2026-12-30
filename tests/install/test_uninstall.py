"""``chief uninstall``: what goes, what stays, and which account it may delete."""

import getpass
import os
from pathlib import Path
from typing import Any

import pytest

from chief.home import code_dir
from chief.install import lifecycle
from chief.install.lifecycle import uninstall
from chief.install.service import ServiceManager
from tests.install.fakes import (
    FAKE_CHIEF_UID,
    FakeRunner,
    RecordingRunner,
    fake_passwd,
    write_record,
)

LAUNCHER_GONE = "sudo rm -f /usr/local/bin/chief"


@pytest.fixture(autouse=True)
def _accounts(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    fake_passwd(monkeypatch, tmp_path, "chief", "custom")


def _remove(tmp_path: Path, **overrides: Any) -> tuple[int, list[str], RecordingRunner]:
    """Run `uninstall --remove-account --yes` on paper, recording its steps."""
    said: list[str] = []
    steps = RecordingRunner()
    kwargs: dict[str, Any] = {
        "service": ServiceManager(
            platform="linux",
            user="chief",
            uid=FAKE_CHIEF_UID,
            home=tmp_path / "chief",
            runner=FakeRunner(),
        ),
        "launcher": Path("/usr/local/bin/chief"),
        "purge_data": False,
        "assume_yes": True,
        "remove_account": True,
        "confirm": lambda _: pytest.fail("must not ask"),
        "say": said.append,
        "execute": steps,
    }
    settings = kwargs | overrides
    return uninstall(**settings), said, settings["execute"]


def test_uninstall_stops_chief_and_removes_the_launcher(
    tmp_path: Path, record: Path
) -> None:
    write_record(record, "chief", FAKE_CHIEF_UID)
    code, said, steps = _remove(tmp_path, remove_account=False)
    assert code == 0
    assert steps.ran == [LAUNCHER_GONE]
    assert any("account kept" in line for line in said)
    assert record.is_file()  # a later run can still remove the account


def test_a_purge_deletes_data_as_chief_never_as_root(tmp_path: Path) -> None:
    """Chief owns the way there: root would follow a link it planted."""
    _, _, steps = _remove(tmp_path, purge_data=True, remove_account=False)
    instance = tmp_path / "chief" / ".chief"
    assert steps.ran == [
        f"sudo -H -u chief rm -rf {instance / 'data'} {instance / 'secrets'}",
        LAUNCHER_GONE,
    ]


def test_a_purge_needs_confirmation(tmp_path: Path) -> None:
    code, _, steps = _remove(
        tmp_path, purge_data=True, assume_yes=False, confirm=lambda _: "n"
    )
    assert code == 1
    assert steps.ran == []


def test_the_account_is_removed_when_asked(tmp_path: Path, record: Path) -> None:
    write_record(record, "chief", FAKE_CHIEF_UID)
    code, said, steps = _remove(tmp_path)
    assert code == 0 and "account chief removed." in said
    # The record goes once the account it names is gone, and the command last: until
    # then the uninstall can be run again.
    assert steps.ran[0].endswith(str(FAKE_CHIEF_UID)) and "pkill" in steps.ran[0]
    assert steps.ran[1:] == [
        "sudo userdel --remove chief",
        "sudo groupdel --force chief",
        f"sudo rm -f {record}",
        LAUNCHER_GONE,
    ]


def test_the_accounts_code_goes_with_it_and_the_question_says_so(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, record: Path
) -> None:
    """Anybody else's clone, as in the test above, stays."""
    write_record(record, "chief", FAKE_CHIEF_UID)
    monkeypatch.setattr(lifecycle, "tree_owner", lambda tree: ("chief", FAKE_CHIEF_UID))
    asked: list[str] = []

    def confirm(question: str) -> str:
        asked.append(question)
        return "y"

    code, _, steps = _remove(
        tmp_path, assume_yes=False, remove_account=False, confirm=confirm
    )
    assert code == 0 and f"chief's code in {code_dir()}" in asked[0]
    assert f"sudo rm -rf {code_dir()}" in steps.ran


def test_an_uninstall_that_stopped_after_the_account_can_be_finished(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, record: Path
) -> None:
    write_record(record, "chief", FAKE_CHIEF_UID)
    fake_passwd(monkeypatch, tmp_path)  # chief is gone
    uid = FAKE_CHIEF_UID
    leftovers = {
        str(uid): [f"sudo rm -rf {code_dir()}"],
        "bob": [],  # a new account that got the same uid: this clone is bob's
    }
    for owner, code_goes in leftovers.items():
        monkeypatch.setattr(lifecycle, "tree_owner", lambda _, o=owner: (o, uid))
        code, _, steps = _remove(tmp_path, purge_data=True)
        assert code == 0
        assert steps.ran == [
            "sudo groupdel --force chief",
            *code_goes,
            f"sudo rm -f {record}",
            LAUNCHER_GONE,
        ]


@pytest.mark.parametrize("desktop", [True, False])
def test_a_mac_loses_its_desktop_setup_even_when_the_account_stays(
    tmp_path: Path, desktop: bool
) -> None:
    service = ServiceManager(
        platform="darwin",
        user="chief",
        uid=FAKE_CHIEF_UID,
        home=tmp_path / "chief",
        desktop=desktop,
        runner=FakeRunner(fails={"launchctl print": "gone"}),
    )
    code, said, steps = _remove(tmp_path, service=service, remove_account=False)
    assert code == 0 and steps.ran[-1] == LAUNCHER_GONE
    window, relay, auto_login, sharing = steps.ran[:4]
    assert "com.chief.window" in window and "com.chief.relay" in relay
    assert "/etc/kcpassword" in auto_login and "dseditgroup" in sharing
    assert any("Screen Sharing is still on" in line for line in said) is desktop


def test_keep_account_answers_the_question(tmp_path: Path, record: Path) -> None:
    write_record(record, "chief", FAKE_CHIEF_UID)
    code, said, steps = _remove(
        tmp_path, assume_yes=False, remove_account=False, keep_account=True
    )
    assert code == 0
    assert steps.ran == [LAUNCHER_GONE]
    assert any("account kept" in line for line in said)


def test_an_account_nothing_recorded_is_never_offered(tmp_path: Path) -> None:
    """A bare `chief` in passwd may be someone else's."""
    code, said, steps = _remove(tmp_path, assume_yes=False)
    assert code == 0
    assert steps.ran == [LAUNCHER_GONE]
    assert any("no account is recorded" in line for line in said)


def test_a_failed_removal_stops_and_fails(tmp_path: Path, record: Path) -> None:
    """groupdel --force after a failed userdel deletes the group out from under
    an account that still exists, and a script reads exit 0 as success."""
    write_record(record, "chief", FAKE_CHIEF_UID)
    code, said, steps = _remove(tmp_path, execute=RecordingRunner(fail="userdel"))
    assert code == 1
    assert "userdel" in steps.ran[-1]  # the command stays, to run this again
    assert "account chief removed." not in said
    assert any("userdel" in line and "failed" in line for line in said)


@pytest.mark.parametrize("mode", [0o664, 0o646])
def test_a_report_others_can_write_never_drives_userdel(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, record: Path, mode: int
) -> None:
    """A record chief's group (or anyone) could rewrite would let the
    less-privileged side pick which account the owner's sudo deletes."""
    write_record(record, "chief", FAKE_CHIEF_UID, mode)
    code, said, steps = _remove(tmp_path)
    assert code == 1
    assert steps.ran == [LAUNCHER_GONE]
    assert any("left alone" in line for line in said)


def test_a_record_under_directories_owned_by_another_account_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, record: Path
) -> None:
    """Whoever owns a directory above the record can replace what is below it.
    Seen from another uid, every tmp directory here is someone else's."""
    write_record(record, "chief", FAKE_CHIEF_UID)
    real = os.getuid()
    monkeypatch.setattr(os, "getuid", lambda: real + 1)
    code, _, steps = _remove(tmp_path)
    assert code == 1
    assert steps.ran == [LAUNCHER_GONE]


def test_a_record_file_owned_by_another_account_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, record: Path
) -> None:
    """The directories all pass; only the record itself belongs to someone
    else — what a record written by chief, not root, looks like."""
    write_record(record, "chief", FAKE_CHIEF_UID)
    real_fstat = os.fstat

    def someone_elses(fd: int) -> os.stat_result:
        info = list(real_fstat(fd)[:10])
        info[4] = os.getuid() + 1  # st_uid
        return os.stat_result(info)

    monkeypatch.setattr(os, "fstat", someone_elses)
    code, said, steps = _remove(tmp_path)
    assert code == 1
    assert steps.ran == [LAUNCHER_GONE]
    assert any("could have been written by another account" in m for m in said)


@pytest.mark.parametrize("link", ["record", "parent"])
def test_a_symlinked_record_or_parent_is_not_followed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, record: Path, link: str
) -> None:
    """A link planted at the record, or at a directory above it, would let
    another account point the read at any file that happens to parse."""
    elsewhere = write_record(
        tmp_path / "elsewhere" / "account", "chief", FAKE_CHIEF_UID
    )
    if link == "record":
        record.parent.mkdir(mode=0o755)
        record.symlink_to(elsewhere)
    else:
        record.parent.symlink_to(elsewhere.parent)
    code, said, steps = _remove(tmp_path)
    assert code == 1
    assert steps.ran == [LAUNCHER_GONE]
    assert any("left alone" in line for line in said)


def test_a_hard_linked_record_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, record: Path
) -> None:
    """Whoever can write the parent can hard-link any root-owned file in; a
    sealed record has exactly one name."""
    write_record(record, "chief", FAKE_CHIEF_UID)
    os.link(record, record.parent / "second-name")
    code, _, steps = _remove(tmp_path)
    assert code == 1
    assert steps.ran == [LAUNCHER_GONE]


def test_a_record_in_a_directory_others_can_write_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, record: Path
) -> None:
    write_record(record, "chief", FAKE_CHIEF_UID)
    record.parent.chmod(0o775)
    code, _, steps = _remove(tmp_path)
    assert code == 1
    assert steps.ran == [LAUNCHER_GONE]


def test_a_record_whose_uid_does_not_match_passwd_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, record: Path
) -> None:
    """A same-named account made after the record is not the one it names."""
    write_record(record, "chief", FAKE_CHIEF_UID + 99)
    code, _, steps = _remove(tmp_path)
    assert code == 1
    assert steps.ran == [LAUNCHER_GONE]


@pytest.mark.parametrize("user", ["root", getpass.getuser()])
def test_root_and_the_caller_are_never_removed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, record: Path, user: str
) -> None:
    write_record(record, user, 0 if user == "root" else os.getuid())
    code, _, steps = _remove(tmp_path, assume_yes=False, confirm=lambda _: user)
    assert code == 1
    assert steps.ran == [LAUNCHER_GONE]


def test_a_custom_account_name_is_never_removed_on_yes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, record: Path
) -> None:
    """Any name but the default came from a file on disk: a flag is not enough."""
    write_record(record, "custom", FAKE_CHIEF_UID + 1)
    code, said, steps = _remove(tmp_path)
    assert code == 0
    assert steps.ran == [LAUNCHER_GONE]
    assert any("type it" in line for line in said)


@pytest.mark.parametrize(("typed", "removed"), [("custom", True), ("y", False)])
def test_a_custom_account_name_must_be_typed_back(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    record: Path,
    typed: str,
    removed: bool,
) -> None:
    write_record(record, "custom", FAKE_CHIEF_UID + 1)
    _, _, steps = _remove(tmp_path, assume_yes=False, confirm=lambda _: typed)
    assert (len(steps.steps) > 1) is removed
