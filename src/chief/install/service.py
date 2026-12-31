"""The autostart service, which starts chief as its own account.

Linux gets a system-level systemd unit, and a Mac a system-level launchd job. A Mac
chief that uses iMessage or a browser gets a second job in its own login, since those
need its desktop. The two take turns (:mod:`chief.handover`).

The ``chief`` command (command.sh) starts and stops it. Only root may change any of
these, so commands go through ``sudo`` unless the caller already has the right.
Definitions come from :mod:`.units`, and all work goes through one injected
``runner``, so tests never touch the machine.
"""

import os
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable
from dataclasses import dataclass
from functools import partial
from pathlib import Path

from chief.handover import BOOT, DESKTOP, LAUNCHD_LABEL
from chief.home import INSTANCE_DIRNAME, code_dir
from chief.install import units
from chief.install.account import default_home
from chief.install.identity import account_home, tree_owner
from chief.install.old_install import old_command_steps
from chief.install.record import record_path, recorded_account
from chief.install.units import (
    SYSTEMD_UNIT,
    SYSTEMD_UNIT_NAME,
    Runner,
    default_path_env,
    default_runner,
    launchd_plist,
    systemd_unit,
)

NOT_INSTALLED = "not installed"
UNKNOWN = "unknown"


@dataclass
class ServiceManager:
    """Install/uninstall/status for the autostart service.

    Attributes:
        platform: ``"darwin"`` or ``"linux"``.
        user: The account chief runs as.
        uid: Its user id.
        home: Its home directory.
        desktop: On a Mac, whether chief also has a job in its desktop login.
        runner: Runs every command; replaceable in tests.
        sleep: Pause between launchd retries; replaceable in tests.
    """

    platform: str
    user: str
    uid: int
    home: Path
    desktop: bool = False
    runner: Runner = default_runner
    sleep: Callable[[float], None] = time.sleep

    def __post_init__(self) -> None:
        """Reject platforms other than macOS and Linux.

        Raises:
            ValueError: ``platform`` is neither ``"darwin"`` nor ``"linux"``.
        """
        if self.platform not in ("darwin", "linux"):
            raise ValueError(f"unsupported platform: {self.platform!r}")

    @classmethod
    def detect(cls, runner: Runner = default_runner) -> "ServiceManager":
        """Build a manager for the chief on this machine.

        Args:
            runner: Runs every command.

        Returns:
            A manager for the recorded account, or without a record for the one that
            owns this checkout. Either may be gone, after half an uninstall.
        """
        platform = "darwin" if sys.platform == "darwin" else "linux"
        recorded = recorded_account(record_path(platform))
        user, uid = recorded or tree_owner(code_dir())
        try:
            home, there = account_home(user), True
        except KeyError:
            home, there = default_home(platform, user), False
        return cls(
            platform=platform,
            user=user,
            uid=uid,
            home=home,
            desktop=platform == "darwin" and there and units.mac_wants_desktop(),
            runner=runner,
        )

    @property
    def instance(self) -> Path:
        """Return chief's instance directory."""
        return self.home / INSTANCE_DIRNAME

    @property
    def definition_path(self) -> Path:
        """Return where the definition of what starts with the machine goes."""
        return SYSTEMD_UNIT if self.platform == "linux" else units.LAUNCHD_DAEMON

    @property
    def _agent_path(self) -> Path:
        return self.home / "Library" / "LaunchAgents" / f"{LAUNCHD_LABEL}.plist"

    @property
    def _desktop_job(self) -> str:
        return f"gui/{self.uid}/{LAUNCHD_LABEL}"

    @property
    def _jobs(self) -> dict[str, Path]:
        """Return a Mac's job definitions by launchd domain, in the order to stop."""
        # The desktop's last: once it ends, the other would start chief again.
        jobs = {"system": units.LAUNCHD_DAEMON}
        return jobs | ({f"gui/{self.uid}": self._agent_path} if self.desktop else {})

    def install(self, *, launcher: Path, start: bool = True) -> bool:
        """Write the definition, replacing any earlier one, and start chief.

        Args:
            launcher: The launcher script the service runs.
            start: Whether to start it now rather than at the next boot.

        Returns:
            Whether chief was started.

        Raises:
            RuntimeError: A command failed.
        """
        self._write(launcher)
        if self.platform == "linux":
            self._checked("systemctl", "daemon-reload")
            self._checked("systemctl", "enable", SYSTEMD_UNIT_NAME)
            if start:
                # Not `start`: a rerun must pick up the new definition.
                self._checked("systemctl", "restart", SYSTEMD_UNIT_NAME)
            return start
        if not start:
            return False
        # Bootstrap of an already-loaded label errors: bootout first (a failure
        # there just means "not loaded").
        for domain in self._jobs:
            self._bootout(domain)
        # The desktop's first: the other then leaves chief to it.
        for domain, definition in reversed(self._jobs.items()):
            # A login that isn't there loads its job when it is.
            there = self._root("launchctl", "print", domain).returncode == 0
            if there or domain == "system":
                self._bootstrap_retrying(domain, definition)
                self._root("launchctl", "kickstart", f"{domain}/{LAUNCHD_LABEL}")
        self._drop_the_old_command()
        return True

    def uninstall(self) -> None:
        """Stop the service and remove its definition."""
        if self.platform == "linux":
            self._root("systemctl", "disable", "--now", SYSTEMD_UNIT_NAME)
            self._checked("rm", "-f", str(SYSTEMD_UNIT))
            self._root("systemctl", "daemon-reload")
            return
        for domain in self._jobs:
            self._bootout(domain)
        if self.desktop:
            self._checked("rm", "-f", str(self._agent_path), as_chief=True)
        # Last: it says whether there is one in chief's login.
        self._checked("rm", "-f", str(units.LAUNCHD_DAEMON))

    def status(self) -> str:
        """Report the service state; needs no rights.

        Returns:
            ``"not installed"``, ``"stopped"``, ``"running"`` or ``"loaded"`` on
            macOS; ``systemctl``'s state on Linux; ``"unknown"`` when it can't be
            read, as from another account when the definition is in chief's home.
        """
        definition, job = self.definition_path, f"system/{LAUNCHD_LABEL}"
        if self.desktop and not definition.exists():
            # An install from before the job that starts with the Mac.
            definition, job = self._agent_path, self._desktop_job
        try:
            definition.stat()
        except PermissionError:
            return UNKNOWN
        except OSError:
            return NOT_INSTALLED
        if self.platform == "darwin":
            # It runs whether chief is in it or, waiting its turn, in the desktop's.
            result = self.runner(["launchctl", "print", job])
            if result.returncode != 0:
                return "stopped"
            return "running" if "state = running" in result.stdout else "loaded"
        result = self.runner(["systemctl", "is-active", SYSTEMD_UNIT_NAME])
        return result.stdout.strip() or UNKNOWN

    def _write(self, launcher: Path) -> None:
        """Put the definitions in place, owned by whoever loads them."""
        path_env = default_path_env(launcher, self.home)
        if self.platform == "linux":
            unit = systemd_unit(
                user=self.user,
                launcher=launcher,
                instance=self.instance,
                path_env=path_env,
            )
            self._place(unit, SYSTEMD_UNIT)
            return
        plist = partial(
            launchd_plist, launcher=launcher, instance=self.instance, path_env=path_env
        )
        if self.desktop:
            self._place(plist(job=DESKTOP), self._agent_path, as_chief=True)
        else:
            # An earlier install may have wanted the desktop.
            self._root("launchctl", "bootout", self._desktop_job)
            self._checked("rm", "-f", str(self._agent_path), as_chief=True)
        job = BOOT if self.desktop else None
        self._place(plist(user=self.user, job=job), units.LAUNCHD_DAEMON)

    def _place(self, text: str, path: Path, *, as_chief: bool = False) -> None:
        """Write a definition; ``as_chief`` for one in chief's home."""
        # In /tmp: a Mac's own temp dir is closed to every account but yours, and
        # chief has to read this. It holds no secret.
        with tempfile.TemporaryDirectory(prefix="chief-service.", dir="/tmp") as made:
            source = Path(made) / path.name
            source.write_text(text)
            source.chmod(0o644)
            source.parent.chmod(0o755)
            if as_chief:
                # Never root there: chief owns that directory, and could have made it
                # a link to somewhere only root may write.
                self._checked("mkdir", "-p", str(path.parent), as_chief=True)
            place = ("install", "-m", "0644", str(source), str(path))
            self._checked(*place, as_chief=as_chief)

    def _drop_the_old_command(self) -> None:
        """Remove the `chief` an older install put in chief's own home."""
        # Only now: launchd ran it until the job was loaded from the new definition.
        for step in old_command_steps(self.home, self.user):
            self.runner(step.command())

    def _bootout(self, domain: str, attempts: int = 20) -> None:
        """Unload the job in a domain, and wait until it is gone."""
        # ``bootout`` returns while the old job drains, and a bootstrap then
        # fails ``5: Input/output error``.
        job = f"{domain}/{LAUNCHD_LABEL}"
        self._root("launchctl", "bootout", job)
        for _ in range(attempts):
            if self._root("launchctl", "print", job).returncode:
                break
            self.sleep(0.5)

    def _bootstrap_retrying(
        self, domain: str, definition: Path, attempts: int = 20
    ) -> None:
        argv = ("launchctl", "bootstrap", domain, str(definition))
        for _ in range(attempts - 1):
            if self._root(*argv).returncode == 0:
                return
            self.sleep(0.5)
        self._checked(*argv)

    def _root(self, *argv: str) -> subprocess.CompletedProcess[str]:
        """Run a command with the rights the service needs."""
        prefix = () if os.getuid() == 0 else ("sudo",)
        return self.runner([*prefix, *argv])

    def _checked(self, *argv: str, as_chief: bool = False) -> None:
        if as_chief:
            mine = os.getuid() == self.uid
            result = self.runner([*(() if mine else ("sudo", "-u", self.user)), *argv])
        else:
            result = self._root(*argv)
        if result.returncode != 0:
            raise RuntimeError(
                f"{' '.join(argv)} failed ({result.returncode}): "
                f"{result.stderr.strip()}"
            )
