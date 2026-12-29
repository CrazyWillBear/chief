"""The ``python -m chief.install`` CLI surface: one argparse table.

Kept apart from :mod:`.commands` so the parser reads as the list of commands
chief and its owner can run, and that file reads as what each one does.
"""

import argparse
import sys
from collections.abc import Sequence
from pathlib import Path

from chief.home import code_dir

DEFAULT_LAUNCHER = Path("/usr/local/bin/chief")

#: Commands the owner runs as themselves, for the sudo they need. Everything else
#: runs as chief, in its instance (launcher.sh).
AS_OWNER = frozenset({"account", "service-install", "start", "stop", "uninstall"})

# Owner commands the running daemon answers. Their words are forwarded exactly
# as typed, so argparse never reads a dash in a name or message as its own flag.
FORWARDED = {
    "squad": "a /squad command, run by the daemon",
    "session": "a /session command, run by the daemon",
}


def _path(typed: str) -> Path:
    """Resolve a path argument now: the command runs from the instance dir."""
    return Path(typed).absolute()


def build_parser() -> argparse.ArgumentParser:
    """Build the argparse parser for every install and lifecycle command.

    Returns:
        The parser, with one required subcommand.
    """
    parser = argparse.ArgumentParser(
        prog="python -m chief.install",
        description="chief install + lifecycle commands",
    )
    sub = parser.add_subparsers(dest="command", required=True)
    for name, text in FORWARDED.items():  # parse_args reads these words itself
        sub.add_parser(name, help=text)
    wizard = sub.add_parser("wizard", help="run the first-run wizard")
    wizard.add_argument("--non-interactive", action="store_true")
    wizard.add_argument(
        "--env-stdin",
        action="store_true",
        help="also read NAME=value lines, the CHIEF_* answers, from stdin",
    )
    account = sub.add_parser("account", help="give chief its own account (install.sh)")
    account.add_argument("--non-interactive", action="store_true")
    account.add_argument("--tree", type=_path, default=code_dir())
    account.add_argument(
        "--report", type=_path, default=None, help="write key=value facts here"
    )
    service_install = sub.add_parser(
        "service-install", help="install + start the autostart service"
    )
    service_install.add_argument("--launcher", type=_path, default=DEFAULT_LAUNCHER)
    service_install.add_argument(
        "--desktop",
        action="store_true",
        help="on a Mac: start with chief's desktop login, not with the machine",
    )
    service_install.add_argument(
        "--no-start",
        action="store_true",
        help="leave starting it to the next boot or login",
    )
    sub.add_parser("start", help="start the daemon via the service")
    sub.add_parser("stop", help="stop the daemon via the service")
    status = sub.add_parser("status", help="service + web UI state")
    status.add_argument("--port", type=int, default=None)
    update_cmd = sub.add_parser("update", help="switch to the newest release tag")
    update_cmd.add_argument("--repo", type=_path, default=code_dir())
    check = sub.add_parser("check-updates", help="is a newer core release out?")
    check.add_argument("--repo", type=_path, default=code_dir())
    release_cmd = sub.add_parser("release", help="cut a release (upstream only)")
    release_cmd.add_argument("part", choices=("major", "minor", "patch"))
    release_cmd.add_argument("--repo", type=_path, default=code_dir())
    uninstall_cmd = sub.add_parser("uninstall", help="remove service + launcher")
    uninstall_cmd.add_argument("--launcher", type=_path, default=DEFAULT_LAUNCHER)
    uninstall_cmd.add_argument("--purge-data", action="store_true")
    uninstall_cmd.add_argument("--yes", action="store_true")
    uninstall_cmd.add_argument(
        "--remove-account",
        action="store_true",
        help="also delete chief's account, its home and the shared group",
    )
    uninstall_cmd.add_argument(
        "--keep-account",
        action="store_true",
        help="keep chief's account without being asked",
    )
    health = sub.add_parser("await-health", help="wait until the web UI answers")
    health.add_argument("--timeout", type=float, default=120.0)
    health.add_argument("--port", type=int, default=None)
    sub.add_parser("web-url", help="print the web UI's address")
    compact_cmd = sub.add_parser(
        "compact", help="force-compact a thread's history via the running daemon"
    )
    compact_cmd.add_argument(
        "thread", help="thread_key to compact (e.g. your iMessage handle)"
    )
    compact_cmd.add_argument(
        "focus", nargs="*", help="what the note should concentrate on"
    )
    compact_cmd.add_argument(
        "--socket", default=None, help="daemon socket path (default: from config)"
    )
    return parser


def parse_args(argv: Sequence[str] | None = None) -> argparse.Namespace:
    """Parse the command line; a forwarded command keeps its words exactly.

    Args:
        argv: The arguments after the program name; None reads ``sys.argv``.

    Returns:
        The parsed arguments; a forwarded command has ``words`` instead of its
        own options.
    """
    argv = sys.argv[1:] if argv is None else list(argv)
    if argv and argv[0] in FORWARDED:
        return argparse.Namespace(command=argv[0], words=argv[1:])
    return build_parser().parse_args(argv)
