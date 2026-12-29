"""The autostart service, which starts chief as its own account.

Linux gets a system-level systemd unit. A Mac gets a system-level launchd job
too, unless chief uses iMessage or a browser: those need its desktop, so the
job then lives in chief's own login and starts when chief logs in.

Only root may change any of these, so commands go through ``sudo`` unless the
caller already has the right. Definitions come from :mod:`.units`, and all work
goes through one injected ``runner``, so tests never touch the machine.
"""

import os
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from chief.home import INSTANCE_DIRNAME, code_dir
from chief.install.identity import account_home, tree_owner
from chief.install.units import (
    LAUNCHD_DAEMON,
    LAUNCHD_LABEL,
    SYSTEMD_UNIT,
    SYSTEMD_UNIT_NAME,
    Runner,
    default_path_env,
    default_runner,
    launchd_plist,
    systemd_unit,
)

NOT_INSTALLED = "not installed"


@dataclass
class ServiceManager:
    """Install/uninstall/start/stop/status for the autostart service.

    Attributes:
        platform: ``"darwin"`` or ``"linux"``.
        user: The account chief runs as.
        uid: Its user id.
        home: Its home directory.
        desktop: On a Mac, whether chief starts with its desktop login rather
            than with the machine.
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
        """Build a manager for the chief whose code this is.

        Args:
            runner: Runs every command.

        Returns:
            A manager for the account that owns the checkout.
        """
        platform = "darwin" if sys.platform == "darwin" else "linux"
        user, uid = tree_owner(code_dir())
        return cls(
            platform=platform,
            user=user,
            uid=uid,
            home=account_home(user),
            desktop=platform == "darwin" and not LAUNCHD_DAEMON.exists(),
            runner=runner,
        )

    @property
    def instance(self) -> Path:
        """Return chief's instance directory."""
        return self.home / INSTANCE_DIRNAME

    @property
    def definition_path(self) -> Path:
        """Return where the service definition goes."""
        if self.platform == "linux":
            return SYSTEMD_UNIT
        return self._agent_path if self.desktop else LAUNCHD_DAEMON

    @property
    def _agent_path(self) -> Path:
        return self.home / "Library" / "LaunchAgents" / f"{LAUNCHD_LABEL}.plist"

    @property
    def _domain(self) -> str:
        return f"gui/{self.uid}" if self.desktop else "system"

    @property
    def _job(self) -> str:
        return f"{self._domain}/{LAUNCHD_LABEL}"

    def logged_in(self) -> bool:
        """Report whether chief's desktop is open, which its job loads into."""
        return self._root("launchctl", "print", f"gui/{self.uid}").returncode == 0

    def install(self, *, launcher: Path, start: bool = True) -> bool:
        """Write the definition, replacing any earlier one, and start chief.

        Args:
            launcher: The launcher script the service runs.
            start: Whether to start it now rather than at the next boot or login.

        Returns:
            Whether chief was started; False when it waits for its first login.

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
        if not start or (self.desktop and not self.logged_in()):
            return False
        # Bootstrap of an already-loaded label errors: bootout first (a failure
        # there just means "not loaded").
        self._bootout()
        self._bootstrap_retrying()
        self._root("launchctl", "kickstart", self._job)
        return True

    def uninstall(self) -> None:
        """Stop the service and remove its definition."""
        if self.platform == "darwin":
            self._bootout()
        else:
            self._root("systemctl", "disable", "--now", SYSTEMD_UNIT_NAME)
        self._checked("rm", "-f", str(self.definition_path), as_chief=self.desktop)
        if self.platform == "linux":
            self._root("systemctl", "daemon-reload")

    def start(self) -> None:
        """Start the service.

        Raises:
            RuntimeError: The start command failed.
        """
        if self.platform == "darwin":
            # Bootstrap covers the post-`chief stop` state; kickstart starts.
            self._bootstrap()
            self._checked("launchctl", "kickstart", self._job)
        else:
            self._checked("systemctl", "start", SYSTEMD_UNIT_NAME)

    def stop(self) -> None:
        """Stop the service.

        Raises:
            RuntimeError: The stop command failed.
        """
        if self.platform == "darwin":
            self._succeeded(self._bootout(), "launchctl bootout")
        else:
            self._checked("systemctl", "stop", SYSTEMD_UNIT_NAME)

    def status(self) -> str:
        """Report the service state; needs no rights when chief itself asks.

        Returns:
            ``"not installed"``, ``"stopped"``, ``"running"`` or ``"loaded"`` on
            macOS; ``systemctl``'s state (or ``"unknown"``) on Linux.
        """
        if not self.definition_path.is_file():
            return NOT_INSTALLED
        if self.platform == "darwin":
            result = self.runner(["launchctl", "print", self._job])
            if result.returncode != 0:
                return "stopped"
            return "running" if "state = running" in result.stdout else "loaded"
        result = self.runner(["systemctl", "is-active", SYSTEMD_UNIT_NAME])
        return result.stdout.strip() or "unknown"

    def _write(self, launcher: Path) -> None:
        """Put the definition in place, owned by whoever launchd or systemd expects."""
        path_env = default_path_env(launcher, self.home)
        if self.platform == "linux":
            text = systemd_unit(
                user=self.user,
                launcher=launcher,
                instance=self.instance,
                path_env=path_env,
            )
        else:
            self._drop_the_other_job()
            text = launchd_plist(
                launcher=launcher,
                instance=self.instance,
                path_env=path_env,
                user=None if self.desktop else self.user,
            )
        # In /tmp: a Mac's own temp dir is closed to every account but yours, and
        # chief has to read this. It holds no secret.
        with tempfile.TemporaryDirectory(prefix="chief-service.", dir="/tmp") as made:
            source = Path(made) / self.definition_path.name
            source.write_text(text)
            source.chmod(0o644)
            source.parent.chmod(0o755)
            place = ("install", "-m", "0644", str(source), str(self.definition_path))
            if self.desktop:
                # As chief, never root: chief owns that directory, and could have
                # made it a link to somewhere only root may write.
                folder = str(self.definition_path.parent)
                self._checked("mkdir", "-p", folder, as_chief=True)
                self._checked(*place, as_chief=True)
            else:
                self._checked(*place)

    def _drop_the_other_job(self) -> None:
        """Remove the job of an install that answered the desktop question otherwise."""
        if self.desktop and LAUNCHD_DAEMON.exists():
            self._root("launchctl", "bootout", f"system/{LAUNCHD_LABEL}")
            self._checked("rm", "-f", str(LAUNCHD_DAEMON))
        elif not self.desktop:
            self._root("launchctl", "bootout", f"gui/{self.uid}/{LAUNCHD_LABEL}")
            self._checked("rm", "-f", str(self._agent_path), as_chief=True)

    def _bootstrap(self) -> bool:
        argv = ("launchctl", "bootstrap", self._domain, str(self.definition_path))
        return self._root(*argv).returncode == 0

    def _bootout(self, attempts: int = 20) -> subprocess.CompletedProcess[str]:
        """Unload the job, and wait until it is gone."""
        # ``bootout`` returns while the old job drains, and a bootstrap then
        # fails ``5: Input/output error``.
        result = self._root("launchctl", "bootout", self._job)
        for _ in range(attempts):
            if self._root("launchctl", "print", self._job).returncode:
                break
            self.sleep(0.5)
        return result

    def _bootstrap_retrying(self, attempts: int = 20) -> None:
        for _ in range(attempts - 1):
            if self._bootstrap():
                return
            self.sleep(0.5)
        self._checked("launchctl", "bootstrap", self._domain, str(self.definition_path))

    def _root(self, *argv: str) -> subprocess.CompletedProcess[str]:
        """Run a command with the rights the service needs."""
        allowed = (0, self.uid) if self.desktop else (0,)
        prefix = () if os.getuid() in allowed else ("sudo",)
        return self.runner([*prefix, *argv])

    def _checked(self, *argv: str, as_chief: bool = False) -> None:
        if as_chief:
            mine = os.getuid() == self.uid
            result = self.runner([*(() if mine else ("sudo", "-u", self.user)), *argv])
        else:
            result = self._root(*argv)
        self._succeeded(result, " ".join(argv))

    def _succeeded(self, result: subprocess.CompletedProcess[str], what: str) -> None:
        if result.returncode != 0:
            raise RuntimeError(
                f"{what} failed ({result.returncode}): {result.stderr.strip()}"
            )
