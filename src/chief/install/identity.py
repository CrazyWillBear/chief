"""Which account may be chief's, and the boot check.

Chief always runs as its own account. An admin one is refused everywhere, since
chief's shell tool would then be able to become root.
"""

import grp
import os
import pwd
from collections.abc import Mapping
from pathlib import Path

from chief.install.record import chief_account, record_path
from chief.install.units import Runner

#: Lets a developer run chief from a clone as themselves. Never for real use: chief
#: then has every right the developer has.
DEV_ENV = "CHIEF_DEV"

#: Groups whose members can become root: through sudo, or by starting a container or
#: a virtual machine that holds the whole disk.
_ADMIN_GROUPS = frozenset(
    {"admin", "sudo", "wheel", "root"}
    | {"docker", "lxd", "incus", "incus-admin", "libvirt"}
)

__all__ = [
    "DEV_ENV",
    "account_home",
    "admin_reason",
    "boot_refusal",
    "sudo_reason",
    "tree_owner",
]


def tree_owner(tree: Path) -> tuple[str, int]:
    """Say whose chief a checkout is: only chief's account may own its code.

    Args:
        tree: The chief checkout.

    Returns:
        The owner's name, or the uid as text when that account is gone, and uid.
    """
    uid = tree.stat().st_uid
    try:
        return pwd.getpwuid(uid).pw_name, uid
    except KeyError:
        return str(uid), uid


def account_home(user: str) -> Path:
    """Look up an account's real home directory.

    Args:
        user: An account that exists.

    Returns:
        Its home from the password database.
    """
    return Path(pwd.getpwnam(user).pw_dir)


def admin_reason(user: str) -> str | None:
    """Say why an account has too many rights to be chief's.

    Args:
        user: An account that exists.

    Returns:
        The reason, or ``None`` for an ordinary account.
    """
    entry = pwd.getpwnam(user)
    if entry.pw_uid == 0:
        return f"{user} is root"
    for gid in os.getgrouplist(user, entry.pw_gid):
        try:
            name = grp.getgrgid(gid).gr_name
        except KeyError:
            continue
        if name in _ADMIN_GROUPS:
            return f"{user} is as good as an admin (it is in the {name} group)"
    return None


def sudo_reason(user: str, runner: Runner) -> str | None:
    """Say so when sudo's own rules let an account run something as root.

    Args:
        user: An account that exists.
        runner: Runs sudo, which may ask the owner for a password.

    Returns:
        The reason, or ``None`` when sudo allows it nothing.
    """
    # In English, whatever the owner's language.
    rules = runner(["env", "LC_ALL=C", "sudo", "-l", "-U", user])
    if "may run the following commands" in rules.stdout:
        return f"{user} may use sudo (see `sudo -l -U {user}`)"
    return None


def boot_refusal(platform: str, environ: Mapping[str, str]) -> str | None:
    """Say why chief must not start as the account it was started from.

    Args:
        platform: ``sys.platform`` value.
        environ: The daemon's environment, which may carry ``CHIEF_DEV``.

    Returns:
        The reason and what to do, or ``None`` when chief may start.
    """
    if environ.get(DEV_ENV) == "1":
        return None
    here = pwd.getpwuid(os.getuid())
    recorded = chief_account(record_path(platform))
    if recorded is not None and recorded != (here.pw_name, here.pw_uid):
        reason = f"this is {here.pw_name}'s account, and chief's is {recorded[0]}"
    elif (admin := admin_reason(here.pw_name)) is not None:
        reason = f"chief needs its own account, and {admin}"
    else:
        return None
    return (
        f"{reason}. Start it with `chief start`, or run install.sh if chief has no "
        f"account yet. To work on chief's code, set {DEV_ENV}=1: chief can then do "
        "anything you can, so never use that for real"
    )
