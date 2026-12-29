"""Fakes the installer tests share: command runners, and chief's account record."""

import getpass
import os
import pwd
import subprocess
from collections.abc import Sequence
from pathlib import Path

import pytest

from chief.install.account_steps import Step

FAKE_CHIEF_UID = 4242


class FakeRunner:
    """Records argv calls; scripted stdout/returncode per command substring."""

    def __init__(
        self,
        stdout: dict[str, str] | None = None,
        fails: dict[str, str] | None = None,
    ) -> None:
        self.calls: list[list[str]] = []
        self._stdout = stdout or {}
        self._fails = fails or {}

    def __call__(self, argv: Sequence[str]) -> "subprocess.CompletedProcess[str]":
        self.calls.append(list(argv))
        joined = " ".join(argv)
        for key, err in self._fails.items():
            if key in joined:
                return subprocess.CompletedProcess(list(argv), 1, "", err)
        for key, out in self._stdout.items():
            if key in joined:
                return subprocess.CompletedProcess(list(argv), 0, out, "")
        return subprocess.CompletedProcess(list(argv), 0, "", "")

    @property
    def ran(self) -> list[str]:
        """Return each command as one line."""
        return [" ".join(call) for call in self.calls]


class RecordingRunner:
    """Records the steps it was handed; scripted failure by argv substring."""

    def __init__(self, fail: str | None = None) -> None:
        self.steps: list[Step] = []
        self._fail = fail

    def __call__(self, step: Step) -> "subprocess.CompletedProcess[str]":
        self.steps.append(step)
        joined = " ".join(step.command())
        rc = 1 if self._fail and self._fail in joined else 0
        return subprocess.CompletedProcess(list(step.command()), rc, "", "")

    @property
    def ran(self) -> list[str]:
        """Return each command as one line."""
        return [" ".join(step.command()) for step in self.steps]


def fake_passwd(monkeypatch: pytest.MonkeyPatch, home: Path, *users: str) -> None:
    """Give this machine made-up accounts: ``users``, ``chief``-like, plus root.

    The caller keeps their real uid, so nothing here can aim a real command at a
    real account.
    """
    uids = {user: FAKE_CHIEF_UID + n for n, user in enumerate(users)}
    uids["root"] = 0
    # On a chief box the suite runs AS chief: its real uid replaces a made-up one.
    uids.setdefault(getpass.getuser(), os.getuid())

    def entry(name: str) -> pwd.struct_passwd:
        if name not in uids:
            raise KeyError(name)
        uid = uids[name]
        return pwd.struct_passwd((name, "x", uid, uid, "", f"{home}/{name}", "/bin/sh"))

    def by_uid(uid: int) -> pwd.struct_passwd:
        return entry(next(name for name, found in uids.items() if found == uid))

    monkeypatch.setattr(pwd, "getpwnam", entry)
    monkeypatch.setattr(pwd, "getpwuid", by_uid)


def write_record(record: Path, user: str, uid: int, mode: int = 0o644) -> Path:
    """Write the account record as the installer seals it."""
    record.parent.mkdir(parents=True, exist_ok=True)
    record.parent.chmod(0o755)
    record.write_text(f"mode=create\nuser={user}\nuid={uid}\n")
    record.chmod(mode)
    return record
