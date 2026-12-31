"""The installer's record of which account is chief's: written, read and checked here.

It decides which account the owner's sudo deletes on uninstall. So it is root-owned
and outside the tree chief owns, and uninstall believes it only after checking that
no other account could have written it or swapped it.
"""

import os
import pwd
import stat
from pathlib import Path

from chief.install.account_steps import Step
from chief.install.grant_check import trusted_inode

# Chief must not be able to touch it, or any directory on its path.
_RECORD_PATHS = {
    "darwin": Path("/Library/Application Support/chief/account"),
    "linux": Path("/var/lib/chief/account"),
}

__all__ = [
    "UntrustedRecord",
    "auto_login_wanted",
    "chief_account",
    "forget_step",
    "record_path",
    "record_steps",
    "record_text",
    "recorded_account",
    "removable_account",
]


def record_path(platform: str) -> Path:
    """Return where the sealed account record lives on this platform.

    Args:
        platform: ``sys.platform`` value.

    Returns:
        The record's path, in a root-owned system directory.
    """
    return _RECORD_PATHS.get(platform, _RECORD_PATHS["linux"])


def record_text(mode: str, user: str, uid: int, auto_login: bool | None) -> str:
    """Write out what the record says.

    Args:
        mode: ``create`` or ``existing``, what the owner chose.
        user: Chief's account name.
        uid: Its user id.
        auto_login: Whether macOS is to log chief in by itself; ``None`` where chief
            needs no desktop.

    Returns:
        The record's ``key=value`` lines.
    """
    text = f"mode={mode}\nuser={user}\nuid={uid}\n"
    if auto_login is None:
        return text
    return f"{text}auto_login={'yes' if auto_login else 'no'}\n"


def record_steps(platform: str, source: Path) -> tuple[Step, ...]:
    """Plan the steps that seal the account record as root.

    Args:
        platform: ``sys.platform`` value.
        source: The owner-written file holding the record's contents.

    Returns:
        The steps, in order.
    """
    dest = record_path(platform)
    return (
        Step(
            "make a root-owned home for the account record",
            ("install", "-d", "-o", "root", "-m", "0755", str(dest.parent)),
            run_as="root",
        ),
        Step(
            # install(1) swaps the file in rather than writing through a link.
            "seal the account record where chief cannot rewrite it",
            ("install", "-o", "root", "-m", "0644", str(source), str(dest)),
            run_as="root",
        ),
    )


def forget_step(record: Path) -> Step:
    """Plan deleting the record, once the account it names is gone.

    Args:
        record: Where it is.

    Returns:
        The step.
    """
    return Step(
        "forget the sealed account record", ("rm", "-f", str(record)), run_as="root"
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


def removable_account(
    report: Path,
) -> tuple[tuple[str, int] | None, str | None]:
    """Read which account uninstall may delete, believing only a sealed record.

    Args:
        report: The ``key=value`` record the installer sealed.

    Returns:
        The recorded name and uid, and why it must be left alone. The first is
        ``None`` when it must, or when no account is recorded.
    """
    try:
        account = recorded_account(report, sealed=True)
    except UntrustedRecord as exc:
        return None, str(exc)
    refusal = _refusal(account)
    return (None if refusal else account), refusal


def _refusal(account: tuple[str, int] | None) -> str | None:
    """Say why a recorded account must never be removed, if it must not."""
    if account is not None and account[1] in (0, os.getuid()):
        return f"{account[0]} is root or the account running this"
    return None
