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
from chief.handover import DESKTOP, running_job
from chief.home import chief_home, code_dir, instance_id
from chief.install.account import DEFAULT_GROUP, DEFAULT_USER
from chief.install.account_setup import StepRunner, default_step_runner, run_steps
from chief.install.account_steps import Step, remove_steps
from chief.install.identity import (
    UntrustedRecord,
    chief_account,
    record_path,
    recorded_account,
    tree_owner,
)
from chief.install.service import ServiceManager
from chief.install.session import desktop_removal_steps
from chief.install.window import window_removal_steps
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
    """Poll until this chief's web UI answers, not another one on its port.

    Args:
        url: The URL to poll.
        timeout: Seconds to keep trying.
        interval: Seconds between attempts.

    Returns:
        ``True`` once it names this instance, ``False`` on timeout.
    """
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            response = httpx.get(
                f"{url}instance",
                timeout=min(2.0, max(0.1, deadline - time.monotonic())),
                follow_redirects=False,
            )
            if response.text == instance_id(chief_home()):
                return True
        except httpx.HTTPError:
            pass
        time.sleep(max(0.0, min(interval, deadline - time.monotonic())))
    return False


def wait_for_desktop(*, timeout: float, interval: float = 1.0) -> bool:
    """Wait until chief has moved into its own desktop.

    Args:
        timeout: Seconds to keep trying.
        interval: Seconds between looks.

    Returns:
        Whether it runs there.
    """
    deadline = time.monotonic() + timeout
    while running_job(chief_home()) != DESKTOP:
        if time.monotonic() > deadline:
            return False
        time.sleep(interval)
    return True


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
    # Last of all, whatever stays: until then this can be run again.
    launcher_step = Step(
        "remove the launcher", ("rm", "-f", str(launcher)), run_as="root"
    )
    # As chief, never root: chief owns the way there, and could have linked it
    # to somebody else's files.
    purge = Step("delete data and secrets", ("rm", "-rf", *data), run_as=service.user)
    mac = service.platform == "darwin"
    # Only the sealed record names the account chief was set up with; a bare
    # `chief` in passwd may be someone else's, and userdel --remove takes the
    # home with it. No record, no question and no steps.
    record = record_path(service.platform)
    account, refusal = _recorded(record)
    # An uninstall that stopped halfway: its home and the data went with it.
    gone = account is not None and chief_account(record) is None
    removal: tuple[Step, ...] = ()
    if account is not None and not keep_account:
        # Chief's code goes too, or it would belong to the next account that gets
        # this uid. A clone that isn't the account's stays, as does that next one's.
        owner = (str(account[1]), account[1]) if gone else account
        code = code_dir() if tree_owner(code_dir()) == owner else None
        if _account_wanted(remove_account, assume_yes, account[0], code, confirm):
            removal = (
                *remove_steps(service.platform, *account, group, gone=gone),
                *_leftover_steps(code, record),
            )
    try:
        run_steps(
            (
                *(
                    (
                        *window_removal_steps(Path.home(), os.getuid()),
                        *desktop_removal_steps(service.user),
                    )
                    if mac
                    else ()
                ),
                *((purge,) if purge_data and not gone else ()),
                *removal,
                launcher_step,
            ),
            io,
            execute,
        )
    except RuntimeError as exc:
        say(f"stopped: {exc}. Run this again once that is fixed.")
        return 1
    say("service + launcher removed.")
    if service.desktop:
        say(
            "Screen Sharing is still on for this Mac: turn it off in System Settings > "
            "General > Sharing if you don't use it."
        )
    if removal and account is not None:
        say(f"account {account[0]} removed.")
        return 0
    if not purge_data:
        say("data + secrets kept (pass --purge-data to remove them).")
    if refusal is not None:
        say(f"account left alone: {refusal}. Remove it by hand if you meant to.")
        return 1 if remove_account else 0
    if account is None:
        say(f"no account is recorded for this install, so {service.user} was kept.")
        return 0
    say(f"account kept (run the installer, then uninstall, to delete {account[0]}).")
    if remove_account and assume_yes and account[0] != DEFAULT_USER:
        say(f"  {account[0]} is not the default name: run without --yes and type it.")
    return 0


def _leftover_steps(code: Path | None, record: Path) -> tuple[Step, ...]:
    """Plan deleting a gone account's code, then the record that names it."""
    return (
        *(
            (Step(f"delete {code}", ("rm", "-rf", str(code)), run_as="root"),)
            if code
            else ()
        ),
        Step(
            "forget the sealed account record",
            ("rm", "-f", str(record)),
            run_as="root",
        ),
    )


def _recorded(record: Path) -> tuple[tuple[str, int] | None, str | None]:
    """Read the sealed record: the account it names, or why it is refused."""
    try:
        account = recorded_account(record, sealed=True)
    except UntrustedRecord as exc:
        return None, str(exc)
    refusal = _refusal(account)
    return (None if refusal else account), refusal


def _refusal(account: tuple[str, int] | None) -> str | None:
    """Say why a recorded account must never be removed, if it must not."""
    if account is not None and account[1] in (0, os.getuid()):
        return f"{account[0]} is root or the account running this"
    return None


def _account_wanted(
    remove_account: bool,
    assume_yes: bool,
    user: str,
    code: Path | None,
    confirm: Callable[[str], str],
) -> bool:
    also = f", and chief's code in {code}," if code else ""
    if user != DEFAULT_USER:
        # A custom name came from a file on disk, so the owner types it back
        # rather than a flag or a "y" sending userdel at it.
        if assume_yes:
            return False
        answer = confirm(
            f"Type {user} to delete that account and its home, chief's instance and "
            f"message store included{also} (anything else keeps it): "
        )
        return answer.strip() == user
    if remove_account:
        return True
    if assume_yes:
        return False
    answer = confirm(
        f"Delete the {user} account and its home (instance and message store){also} "
        "too? [y/N] "
    )
    return answer.strip().lower() in ("y", "yes")
