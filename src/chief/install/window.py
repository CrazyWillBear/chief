"""The window that opens chief's desktop at the owner's login, on a Mac.

macOS opens another account's desktop only when somebody logs in to it, over Screen
Sharing for one, and Screen Sharing refuses this Mac's own address ("You cannot
control your own screen", macOS 26.6). It accepts another port, so one launchd job in
the owner's account passes that port on to Screen Sharing's. The other opens the
window at login, unless chief's desktop is open. Both run macOS's own programs only.
"""

import plistlib
import re
from pathlib import Path

from chief.install.account_steps import Step
from chief.install.units import Runner, default_runner

RELAY = "com.chief.relay"
WINDOW = "com.chief.window"
PORTS = range(5901, 5910)

__all__ = [
    "PORTS",
    "window_jobs",
    "window_port",
    "window_removal_steps",
    "window_steps",
]

#: In a line of `netstat -anv`, a port macOS itself (launchd, pid 1) listens on. The
#: pid follows four numbers, and since macOS 26 the program's name.
_BY_LAUNCHD = r"LISTEN( +[0-9]+){4} +(launchd:)?1 "

#: ``$0`` is chief's account and ``$1`` the port. Finder is the one sign of an open
#: desktop another account may see. The relay's port is launchd's: any other program
#: there must not get chief's password.
_OPEN = rf"""
pgrep -u "$0" -x Finder >/dev/null && exit 0
for _ in 1 2 3 4 5 6 7 8 9 10; do
  if netstat -anv -p tcp | grep -Eq "127\.0\.0\.1\.$1 .*{_BY_LAUNCHD}"; then
    exec open "vnc://$0@127.0.0.1:$1"
  fi
  sleep 1
done
exec osascript -e "display alert \"The desktop of $0 can not be opened from here\" \
message \"Port $1 is in use, or its relay is not running. Until its desktop is open, \
chief has no browser and no iMessage. Connect to this Mac over Screen Sharing from \
another computer and log in as $0, or log in as $0 on its own screen. Running the \
installer again sets this up anew.\""
"""


def _folder(home: Path) -> Path:
    return home / "Library" / "LaunchAgents"


def window_jobs(user: str, port: int) -> dict[str, str]:
    """Render the two launchd jobs.

    Args:
        user: Chief's account name.
        port: The local port that leads to Screen Sharing.

    Returns:
        Each job's plist text by its label.
    """
    jobs = (
        {
            "Label": RELAY,
            "ProgramArguments": ["/usr/bin/nc", "127.0.0.1", "5900"],
            "inetdCompatibility": {"Wait": False},
            "Sockets": {
                "Listeners": {
                    "SockNodeName": "127.0.0.1",
                    "SockServiceName": str(port),
                }
            },
        },
        {
            "Label": WINDOW,
            "ProgramArguments": ["/bin/sh", "-c", _OPEN, user, str(port)],
            "RunAtLoad": True,
        },
    )
    return {
        str(job["Label"]): plistlib.dumps(job, sort_keys=False).decode() for job in jobs
    }


def window_port(home: Path, runner: Runner = default_runner) -> int:
    """Pick the relay's port: the one it has, or the first that is free.

    Args:
        home: The owner's home directory.
        runner: Runs the probe command; replaceable in tests.

    Returns:
        The port.

    Raises:
        RuntimeError: Other programs have all of them.
    """
    listening = {
        line.split()[3].rpartition(".")[2]: bool(re.search(_BY_LAUNCHD, line))
        for line in runner(["netstat", "-anv", "-p", "tcp"]).stdout.splitlines()
        if " LISTEN " in line
    }
    try:
        relay = plistlib.loads((_folder(home) / f"{RELAY}.plist").read_bytes())
        kept = int(relay["Sockets"]["Listeners"]["SockServiceName"])
    except (OSError, plistlib.InvalidFileException, KeyError, ValueError):
        kept = None
    if kept is not None and listening.get(str(kept), True):
        return kept
    for port in PORTS:
        if str(port) not in listening:
            return port
    raise RuntimeError(
        f"chief's desktop needs one free port from {PORTS[0]} to {PORTS[-1]}, and "
        "other programs on this Mac have all of them"
    )


def window_steps(source: Path, home: Path) -> tuple[Step, ...]:
    """Plan putting both jobs in the owner's account; they load at the next login.

    Args:
        source: The folder that holds their plists.
        home: The owner's home directory.

    Returns:
        The steps, in order.
    """
    return (
        Step("make a folder for your login jobs", ("mkdir", "-p", str(_folder(home)))),
        *(
            Step(
                description,
                (
                    "install",
                    "-m",
                    "0644",
                    str(source / f"{label}.plist"),
                    str(_folder(home) / f"{label}.plist"),
                ),
            )
            for label, description in (
                (RELAY, "let this Mac open a Screen Sharing window to itself"),
                (WINDOW, "open that window when you log in and chief's desktop isn't"),
            )
        ),
    )


def window_removal_steps(home: Path, uid: int) -> tuple[Step, ...]:
    """Plan removing both jobs, which also closes the relay's port.

    Args:
        home: The owner's home directory.
        uid: The owner's user id.

    Returns:
        The steps; each does nothing when its job isn't there.
    """
    return tuple(
        Step(
            f"remove {label} from your login",
            (
                "sh",
                "-c",
                'launchctl bootout "gui/$1/$0" 2>/dev/null; rm -f "$2"',
                label,
                str(uid),
                str(_folder(home) / f"{label}.plist"),
            ),
        )
        for label in (WINDOW, RELAY)
    )
