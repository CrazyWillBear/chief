"""Service-definition rendering + the shared subprocess runner.

Pure functions so tests can pin the generated launchd plist / systemd unit
content byte-for-byte.
"""

import plistlib
import subprocess
from collections.abc import Callable, Sequence
from pathlib import Path

from chief.handover import BOOT, JOB_ENV, LAUNCHD_LABEL

SYSTEMD_UNIT_NAME = "chief.service"
SYSTEMD_UNIT = Path("/etc/systemd/system") / SYSTEMD_UNIT_NAME
#: Where the job that starts with a Mac goes.
LAUNCHD_DAEMON = Path("/Library/LaunchDaemons") / f"{LAUNCHD_LABEL}.plist"


def mac_wants_desktop() -> bool:
    """Say whether this Mac's chief has a second job, in its own desktop."""
    try:
        job = plistlib.loads(LAUNCHD_DAEMON.read_bytes())
    except FileNotFoundError:
        return True  # an install from before the job that starts with the Mac
    return bool(job["EnvironmentVariables"].get(JOB_ENV) == BOOT)


#: Runs one command, capturing output, never raising on non-zero exit.
Runner = Callable[[Sequence[str]], "subprocess.CompletedProcess[str]"]


def default_runner(argv: Sequence[str]) -> "subprocess.CompletedProcess[str]":
    """Run one command, capturing output without raising on failure.

    Args:
        argv: The command and its arguments.

    Returns:
        The finished process; a missing binary yields exit code 127.
    """
    try:
        return subprocess.run(list(argv), capture_output=True, text=True, check=False)
    except FileNotFoundError:
        return subprocess.CompletedProcess(
            list(argv), 127, stdout="", stderr=f"{argv[0]}: command not found"
        )


def default_path_env(launcher: Path, home: Path) -> str:
    """Build a PATH that reaches the launcher, uv and Homebrew from a service.

    Args:
        launcher: The launcher script; its directory comes first.
        home: The home of the account the service runs as.

    Returns:
        The de-duplicated, colon-joined PATH.
    """
    candidates = [
        str(launcher.parent),
        str(home / ".local" / "bin"),
        "/opt/homebrew/bin",
        "/usr/local/bin",
        "/usr/bin",
        "/bin",
    ]
    seen: list[str] = []
    for candidate in candidates:
        if candidate not in seen:
            seen.append(candidate)
    return ":".join(seen)


def systemd_unit(*, user: str, launcher: Path, instance: Path, path_env: str) -> str:
    """Render the systemd unit that runs the daemon.

    Args:
        user: The account it runs as.
        launcher: The launcher script the unit executes.
        instance: The instance directory, the daemon's working directory.
        path_env: The ``PATH`` the service runs with.

    Returns:
        The unit file text.
    """
    return (
        "[Unit]\n"
        "Description=chief — personal AI agent (host-native daemon)\n"
        "After=network-online.target\n\n"
        "[Service]\n"
        f"User={user}\n"
        f"ExecStart={launcher} run\n"
        f"WorkingDirectory={instance}\n"
        f'Environment="PATH={path_env}"\n'
        f'Environment="CHIEF_HOME={instance}"\n'
        "Restart=on-failure\n"
        "RestartSec=5\n\n"
        "[Install]\n"
        "WantedBy=multi-user.target\n"
    )


#: The launchd job's first binary. macOS attributes Full Disk Access (which
#: reading Messages' chat.db needs) to it, so it must be one whose grant
#: survives upgrades: Apple's /bin/bash keeps its path and signature, while a
#: Homebrew bash or uv gets a new Cellar path on every `brew upgrade` and
#: silently loses the grant at the next restart.
LAUNCHD_SHELL = "/bin/bash"


def launchd_plist(
    *,
    launcher: Path,
    instance: Path,
    path_env: str,
    user: str | None = None,
    job: str | None = None,
) -> str:
    """Render the launchd plist that runs the daemon.

    Args:
        launcher: The launcher script the job executes.
        instance: The instance directory: working directory, and home of the log,
            which the launcher opens itself: launchd may do that as root.
        path_env: The ``PATH`` the service runs with.
        user: The account a system-level job runs as; ``None`` for a job that
            loads in that account's own login.
        job: Which of chief's two jobs it is; ``None`` when it has one.

    Returns:
        The plist XML text.
    """
    payload = {
        "Label": LAUNCHD_LABEL,
        **({"UserName": user} if user else {}),
        "ProgramArguments": [LAUNCHD_SHELL, str(launcher), "run"],
        "WorkingDirectory": str(instance),
        "EnvironmentVariables": {
            "PATH": path_env,
            "CHIEF_HOME": str(instance),
            "CHIEF_LOG": str(instance / "data" / "chief.log"),
            **({JOB_ENV: job} if job else {}),
        },
        "RunAtLoad": True,
        # Restart crashes, but let `chief stop` (bootout) actually stop it.
        "KeepAlive": {"SuccessfulExit": False},
    }
    return plistlib.dumps(payload, sort_keys=False).decode()
