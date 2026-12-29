"""Lifecycle basics: health polling and uninstall.

``update`` is big enough to own a module — see :mod:`.update`. The CLI
wrapping these lives in :mod:`.commands`.
"""

import os
import time
from collections.abc import Callable
from pathlib import Path

import httpx

from chief.config import load_config
from chief.home import code_dir
from chief.install.account import DEFAULT_GROUP, DEFAULT_USER
from chief.install.account_setup import StepRunner, default_step_runner, run_steps
from chief.install.account_steps import Step, remove_steps
from chief.install.identity import UntrustedRecord, chief_account, record_path
from chief.install.service import ServiceManager
from chief.install.session import desktop_removal_steps
from chief.install.wizard_io import WizardIO


def web_url(port: int | None = None) -> str:
    """Build the web UI's local URL.

    Args:
        port: Port override; defaults to the configured ``web_port``.

    Returns:
        The URL, with a trailing slash.
    """
    config = load_config()
    return f"http://127.0.0.1:{port or config.web_port}/"


def wait_for_health(url: str, *, timeout: float, interval: float = 0.25) -> bool:
    """Poll until the web UI answers; a login redirect counts.

    Args:
        url: The URL to poll.
        timeout: Seconds to keep trying.
        interval: Seconds between attempts.

    Returns:
        ``True`` once any answer below 500 arrives, ``False`` on timeout.
    """
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            response = httpx.get(
                url,
                timeout=min(2.0, max(0.1, deadline - time.monotonic())),
                follow_redirects=False,
            )
            if response.status_code < 500:
                return True
        except httpx.HTTPError:
            pass
        time.sleep(max(0.0, min(interval, deadline - time.monotonic())))
    return False


def uninstall(
    *,
    service: ServiceManager,
    launcher: Path,
    purge_data: bool,
    assume_yes: bool,
    remove_account: bool = False,
    keep_account: bool = False,
    group: str = DEFAULT_GROUP,
    confirm: Callable[[str], str] = input,
    say: Callable[[str], None] = print,
    execute: StepRunner = default_step_runner,
) -> int:
    """Remove the service and launcher, and optionally data and the account.

    Only the account named by the root-sealed account record is ever offered
    for removal, and only when no other account could have written or swapped
    that record. A name other than the default must be typed back, so ``--yes``
    never removes one.

    Args:
        service: The autostart service to remove.
        launcher: The launcher script to delete.
        purge_data: Also delete the instance's ``data/`` and ``secrets/``.
        assume_yes: Skip confirmation; the account is then kept unless
            ``remove_account`` is set.
        remove_account: Delete chief's account without asking.
        keep_account: Keep chief's account without asking.
        group: The shared group's name.
        confirm: Prompts the owner and returns their answer.
        say: Sink for progress lines.
        execute: Runs each step that needs another account's rights.

    Returns:
        ``0`` on success, ``1`` if the owner declined the data purge, or asked
        for the account's removal and it was refused, or a step failed.
    """
    # The account is removed only on request: its home holds chief's instance
    # and its own message store.
    data = (str(service.instance / "data"), str(service.instance / "secrets"))
    if purge_data and not assume_yes:
        answer = confirm(f"Delete {data[0]} and {data[1]} too? [y/N] ")
        if answer.strip().lower() not in ("y", "yes"):
            say("aborted — nothing removed.")
            return 1
    service.uninstall()
    io = WizardIO(say=say)
    remove = Step("remove the launcher", ("rm", "-f", str(launcher)), run_as="root")
    # As chief, never root: chief owns the way there, and could have linked it
    # to somebody else's files.
    purge = Step("delete data and secrets", ("rm", "-rf", *data), run_as=service.user)
    try:
        run_steps((remove, *((purge,) if purge_data else ())), io, execute)
    except RuntimeError as exc:
        say(f"stopped: {exc}.")
        return 1
    say("service + launcher removed.")
    if not purge_data:
        say("data + secrets kept (pass --purge-data to remove them).")
    # Only the sealed record names the account chief was set up with; a bare
    # `chief` in passwd may be someone else's, and userdel --remove takes the
    # home with it. No record, no question and no steps.
    record = record_path(service.platform)
    account, refusal = _recorded(record)
    if refusal is not None:
        say(f"account left alone: {refusal}. Remove it by hand if you meant to.")
        return 1 if remove_account else 0
    if account is None:
        say(f"no account is recorded for this install, so {service.user} was kept.")
        return 0
    user = account[0]
    steps = (
        *(desktop_removal_steps(user) if service.platform == "darwin" else ()),
        *remove_steps(service.platform, user, group),
        Step(
            # Or the next account made with this uid would own chief's code.
            f"give {code_dir()} to root",
            ("chown", "-R", "0:0", str(code_dir())),
            run_as="root",
        ),
        # Last, once the account it names is gone; the run stops before it if not.
        Step(
            "forget the sealed account record",
            ("rm", "-f", str(record)),
            run_as="root",
        ),
    )
    if keep_account or not _account_wanted(remove_account, assume_yes, user, confirm):
        say(f"account kept (pass --remove-account to delete {user}).")
        if remove_account and assume_yes and user != DEFAULT_USER:
            say(f"  {user} is not the default name: run without --yes and type it.")
        return 0
    try:
        run_steps(steps, io, execute)
    except RuntimeError as exc:
        say(f"account {user} not removed: {exc}.")
        return 1
    say(f"account {user} removed.")
    return 0


def _recorded(record: Path) -> tuple[tuple[str, int] | None, str | None]:
    """Read the sealed record: the account it names, or why it is refused."""
    try:
        account = chief_account(record, sealed=True)
    except UntrustedRecord as exc:
        return None, str(exc)
    return account, _refusal(account)


def _refusal(account: tuple[str, int] | None) -> str | None:
    """Say why a recorded account must never be removed, if it must not."""
    if account is not None and account[1] in (0, os.getuid()):
        return f"{account[0]} is root or the account running this"
    return None


def _account_wanted(
    remove_account: bool,
    assume_yes: bool,
    user: str,
    confirm: Callable[[str], str],
) -> bool:
    if user != DEFAULT_USER:
        # A custom name came from a file on disk, so the owner types it back
        # rather than a flag or a "y" sending userdel at it.
        if assume_yes:
            return False
        answer = confirm(
            f"Type {user} to delete that account and its home, chief's instance and "
            "message store included (anything else keeps it): "
        )
        return answer.strip() == user
    if remove_account:
        return True
    if assume_yes:
        return False
    answer = confirm(
        f"Delete the {user} account and its home (instance and message store) too? "
        "[y/N] "
    )
    return answer.strip().lower() in ("y", "yes")
