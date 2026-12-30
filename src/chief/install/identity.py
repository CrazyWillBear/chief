"""Which account is chief's: the installer's record of it, and the boot check.

Chief always runs as its own account. An admin one is refused everywhere, since
chief's shell tool would then be able to become root.
"""

import grp
import os
import pwd
import stat
from collections.abc import Mapping
from pathlib import Path

from chief.install.grant_check import trusted_inode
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

# Root-owned and outside the tree chief owns: this record decides which account
# the owner's sudo deletes on uninstall, so chief must not be able to touch it
# or any directory on its path.
_RECORD_PATHS = {
    "darwin": Path("/Library/Application Support/chief/account"),
    "linux": Path("/var/lib/chief/account"),
}

__all__ = [
    "DEV_ENV",
    "UntrustedRecord",
    "account_home",
    "admin_reason",
    "auto_login_wanted",
    "boot_refusal",
    "chief_account",
    "record_path",
    "recorded_account",
    "sudo_reason",
    "tree_owner",
]


def record_path(platform: str) -> Path:
    """Return where the sealed account record lives on this platform.

    Args:
        platform: ``sys.platform`` value.

    Returns:
        The record's path, in a root-owned system directory.
    """
    return _RECORD_PATHS.get(platform, _RECORD_PATHS["linux"])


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


class UntrustedRecord(Exception):
    """The account report exists but another account could have written it."""


def chief_account(report: Path) -> tuple[str, int] | None:
    """Look up chief's own account from the installer's report.

    Args:
        report: The ``key=value`` record the installer sealed.

    Returns:
        Chief's user name and uid, or ``None`` when no account is recorded, or it
        is gone.
    """
    recorded = recorded_account(report)
    if recorded is None:
        return None
    try:
        entry = pwd.getpwnam(recorded[0])
    except KeyError:
        return None
    return entry.pw_name, entry.pw_uid


def recorded_account(report: Path, *, sealed: bool = False) -> tuple[str, int] | None:
    """Read which account the record names, whether or not it still exists.

    Args:
        report: The ``key=value`` record the installer sealed.
        sealed: Only believe a report no other account could have written or
            swapped, whose recorded ``uid`` matches the passwd entry.

    Returns:
        The recorded name and uid, or ``None`` when no account is recorded.

    Raises:
        UntrustedRecord: ``sealed`` was asked for and the report fails it.
    """
    try:
        text = _read_sealed(report) if sealed else report.read_text()
        fields = dict(line.split("=", 1) for line in text.splitlines() if "=" in line)
        if fields.get("mode") not in ("create", "existing"):
            return None
        user, uid = fields["user"], int(fields["uid"])
    except (OSError, KeyError, ValueError):
        return None
    if sealed and (now := _uid(user)) not in (None, uid):
        # A same-named account made after the record is not the one it names.
        raise UntrustedRecord(f"{report} names uid {uid}, not {now}")
    return user, uid


def auto_login_wanted(report: Path) -> bool:
    """Say whether the owner asked macOS to log chief in by itself.

    Args:
        report: The ``key=value`` record the installer sealed.

    Returns:
        Whether it says so; False when an older installer wrote it, or there is none.
    """
    try:
        return "auto_login=yes" in report.read_text().splitlines()
    except OSError:
        return False


def _uid(user: str) -> int | None:
    try:
        return pwd.getpwnam(user).pw_uid
    except KeyError:
        return None


def _read_sealed(report: Path) -> str:
    """Read the report through one no-follow fd, refusing one others could swap."""
    # Every directory on the path is checked, not just the file: a writable or
    # symlinked ancestor lets another account point the read anywhere, and a
    # writable parent lets it hard-link in any root-owned file. Ancestors that
    # nobody else can write cannot change under us between check and open.
    parent = report.parent
    for directory in (parent, *parent.parents):
        info = os.lstat(directory)
        if stat.S_ISLNK(info.st_mode) or not trusted_inode(
            info, sticky_ok=directory != parent
        ):
            raise UntrustedRecord(f"{directory} could be changed by another account")
    try:
        fd = os.open(report, os.O_RDONLY | os.O_NOFOLLOW)
    except FileNotFoundError:
        raise
    except OSError as exc:  # ELOOP: a symlink planted where the report goes
        raise UntrustedRecord(f"{report} cannot be opened safely ({exc})") from exc
    with os.fdopen(fd) as f:
        info = os.fstat(f.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise UntrustedRecord(f"{report} is not a single-linked regular file")
        if not trusted_inode(info, sticky_ok=False):
            raise UntrustedRecord(
                f"{report} could have been written by another account"
            )
        return f.read()
