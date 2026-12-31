"""The ``python -m chief.install`` CLI: dispatch over the lifecycle ops.

The argument parser — the CLI's public surface — lives in :mod:`.cli`.
"""

import argparse
import asyncio
import getpass
import logging
import os
import sys
from collections.abc import Sequence
from pathlib import Path

from chief.config import Config, load_config
from chief.handover import DESKTOP, running_job
from chief.home import chief_home, code_dir, enter_home
from chief.install.account_setup import StepFailed, setup_account
from chief.install.cli import AS_OWNER, FORWARDED, parse_args
from chief.install.lifecycle import (
    uninstall,
    wait_for_desktop,
    wait_for_health,
    web_url,
)
from chief.install.look import bullet, error, heading, note, ok
from chief.install.posture import read_posture
from chief.install.service import ServiceManager
from chief.install.update_box import update_box
from chief.install.updatecheck import STATUS_PATH, refresh
from chief.install.wizard import WizardIO, run_wizard
from chief.socket_client import command_line, refused, send_once
from chief.startcheck import check_startable

DEFAULT_CONFIG = Path("config.yaml")
DEFAULT_CONFIG_TEMPLATE = code_dir() / "config.default.yaml"


def ensure_config(
    config_path: Path = DEFAULT_CONFIG,
    template: Path = DEFAULT_CONFIG_TEMPLATE,
) -> bool:
    """Seed config.yaml from the tracked template on first run.

    Args:
        config_path: The install-local config file to create.
        template: The tracked template to copy it from.

    Returns:
        ``True`` when a fresh copy was made.
    """
    # config.yaml lives in the instance dir, so wizard edits never touch the checkout.
    if config_path.exists() or not template.exists():
        return False
    config_path.write_text(template.read_text())
    return True


def _startable_config() -> Config | None:
    """Load the config the way a start would, or say why chief could not start from it.

    Returns:
        The config, or ``None`` after printing the reason to stderr.
    """
    try:
        return check_startable()
    except Exception as exc:
        # Any failure to load or build refuses the command: a config chief cannot
        # start from leaves it down, and nothing rolls a start back.
        print(
            "error: chief could not start from config.yaml; nothing changed\n"
            f"{type(exc).__name__}: {exc}",
            file=sys.stderr,
        )
        return None


def _update(repo_dir: Path, packages_only: bool) -> int:
    """Run ``chief update`` against the configured sources."""
    config = _startable_config()
    if config is None:
        return 1
    switched: list[str] = []
    code = update_box(
        repo_dir=repo_dir,
        config=config,
        on_switched=switched.append,
        retry_reverted=True,
        packages_only=packages_only,
    )
    if switched:
        print(
            "restart to run it: `chief stop && chief start` — it reverts itself "
            "if it fails to boot."
        )
    return code


def _ask_daemon(command: str, words: Sequence[str]) -> int:
    """Run an owner command in the running daemon and print its reply.

    The words travel as JSON, so a name or message arrives exactly as typed. A
    refusal goes to stderr with a non-zero exit, as does an unreachable daemon.

    Args:
        command: The command's name, such as ``squad``.
        words: Its words, exactly as given.

    Returns:
        The process exit code.
    """
    socket_path = str(load_config().socket_path)
    job_thread = f"command-job-{os.getpid()}"  # one per process: see compact
    try:
        reply = asyncio.run(
            send_once(socket_path, job_thread, command_line(command, words))
        )
    except ConnectionError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    if refused(reply):
        print(reply, file=sys.stderr)
        return 1
    print(reply)
    return 0


def _dispatch(args: argparse.Namespace) -> int:  # noqa: PLR0911
    command: str = args.command
    if command == "wizard":
        ensure_config()
        given = sys.stdin.read().splitlines() if args.env_stdin else []
        answers = dict(line.split("=", 1) for line in given if "=" in line)
        run_wizard(
            secrets_dir=Path("secrets"),
            config_path=DEFAULT_CONFIG,
            io=WizardIO(),
            interactive=not args.non_interactive,
            env={**os.environ, **answers},
        )
        return 0
    if command == "account":
        setup = setup_account(
            platform="darwin" if sys.platform == "darwin" else "linux",
            owner=getpass.getuser(),
            home=Path.home(),
            io=WizardIO(),
            interactive=not args.non_interactive,
            tree=args.tree,
            report=args.report,
        )
        if setup.manual:
            print(heading("Good to know for later"))
        for line in setup.manual:
            print(bullet(line))
        print()
        return 0
    if command == "service-install":
        service = ServiceManager.detect()
        service.desktop = args.desktop
        started = service.install(launcher=args.launcher, start=not args.no_start)
        print(
            ok(
                "autostart service installed and started"
                if started
                else "autostart service installed, not started yet"
            )
        )
        return 0
    if command == "status":
        service = ServiceManager.detect()
        print(f"service: {service.status()}")
        url = web_url(args.port)
        up = wait_for_health(url, timeout=2.0)
        print(f"web:     {url} ({'responding' if up else 'not responding'})")
        state = read_posture(
            platform=service.platform, user=service.user, uid=service.uid
        )
        print(f"disk:    encryption {state.encryption}")
        print(f"login:   auto {state.auto_login}, session {state.session}")
        print(f"posture: {state.summary()}")
        return 0
    if command == "update":
        return _update(args.repo, args.packages_only)
    if command == "check-updates":
        # Synchronous on purpose: the daemon's hook reads the cache this writes,
        # but someone typing the command wants an answer, not yesterday's.
        status = refresh(
            args.repo,
            source=load_config().update_source,
            status_path=chief_home() / STATUS_PATH,
        )
        if status is None:
            print("could not check: git did not answer (offline? auth?)")
            return 1
        if not status.behind:
            print(f"up to date ({status.latest}).")
            return 0
        running = status.current or "an unrecorded base"
        print(
            f"{status.latest} is out (this box is on {running}) — run `chief update`."
        )
        return 0
    if command == "uninstall":
        return uninstall(
            service=ServiceManager.detect(),
            launcher=args.launcher,
            purge_data=args.purge_data,
            assume_yes=args.yes,
            remove_account=args.remove_account,
            keep_account=args.keep_account,
        )
    if command == "await-health":
        url = web_url(args.port)
        if args.desktop and not wait_for_desktop(timeout=args.timeout):
            print("chief does not run in its own desktop yet.")
            return 1
        if wait_for_health(url, timeout=args.timeout):
            if args.desktop and running_job(chief_home()) != DESKTOP:
                print("chief started in its desktop, but did not stay there.")
                return 1
            print(ok(f"The web page is up: {url}"))
            return 0
        print(
            f"chief's web UI did not answer within {args.timeout:.0f}s: {url} "
            "(if something else does, it holds chief's port)"
        )
        return 1
    if command == "web-url":
        print(web_url())
        return 0
    if command in FORWARDED:
        return _ask_daemon(command, args.words)
    if command == "compact":
        # A one-shot socket client: the compaction runs in the live daemon so
        # the cached in-memory session is folded too (a bare DB rewrite would be
        # clobbered by that session's next commit). The socket forces a `cli:`
        # thread, so the target thread rides as the `/compact` argument.
        socket_path = args.socket or str(load_config().socket_path)
        # Per-pid thread id: the socket adapter keeps only the last writer per
        # thread_key, so two concurrent `chief compact` runs must not collide.
        job_thread = f"compact-job-{os.getpid()}"
        text = " ".join(["/compact", f"thread={args.thread}", *args.focus])
        try:
            reply = asyncio.run(send_once(socket_path, job_thread, text))
        except ConnectionError as exc:
            print(f"error: {exc}", file=sys.stderr)
            return 1
        print(reply)
        return 0
    raise AssertionError(f"unhandled command: {command}")


class _Asides(logging.Handler):
    """Shows a library's or the config's warnings as asides."""

    def emit(self, record: logging.LogRecord) -> None:
        print(note(self.format(record), sys.stderr), file=sys.stderr)


def _quiet_level(args: argparse.Namespace) -> int:
    """Pick which log lines the terminal gets."""
    # install.sh runs these two right after a plain await-health, which loaded the same
    # config and gave its warnings already.
    again = args.command == "web-url" or (
        args.command == "await-health" and args.desktop
    )
    return logging.ERROR if again else logging.WARNING


def main(argv: Sequence[str] | None = None) -> int:
    """Dispatch one lifecycle command.

    Args:
        argv: Command-line arguments; ``None`` reads ``sys.argv``.

    Returns:
        The process exit code.
    """
    args = parse_args(argv)
    logging.basicConfig(
        level=_quiet_level(args), format="%(message)s", handlers=[_Asides()]
    )
    try:
        # The rest run as chief. These run as the owner, who has no instance.
        if args.command not in AS_OWNER:
            enter_home()
        return _dispatch(args)
    except StepFailed as exc:
        print(f"\n{exc.shown}", file=sys.stderr)
        return 1
    except RuntimeError as exc:
        print(f"\n{error(str(exc))}", file=sys.stderr)
        return 1
