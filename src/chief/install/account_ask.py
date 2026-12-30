"""The account questions: which account, what chief will use, what it may reach.

Asking is separated from doing (:mod:`.account_setup`) so the answers can be
inspected and pinned without a terminal or a machine to change.
"""

import os
import pwd
import re
from dataclasses import dataclass, field
from pathlib import Path

from chief.install.account import DEFAULT_USER
from chief.install.grant_check import grant_reason
from chief.install.identity import admin_reason
from chief.install.session import Desktop, password_conflict, password_works
from chief.install.wizard_io import MIN_PASSWORD_LENGTH, WizardIO

CREATE = "create"
EXISTING = "existing"
_ACCOUNT_NAME = re.compile(r"^[a-z_][a-z0-9_-]{0,31}$")

__all__ = [
    "CREATE",
    "EXISTING",
    "Answers",
    "account_exists",
    "ask",
    "ask_auto_login",
    "ask_password",
    "unusable_reason",
]


@dataclass(frozen=True)
class Answers:
    """What the owner chose in the account questions.

    Attributes:
        choice: Create or existing.
        browser: Whether chief will use a web browser.
        imessage: Whether chief will use iMessage; always False on Linux.
        read: Directories chief may read.
        write: Directories chief may read and write.
    """

    choice: str
    user: str = DEFAULT_USER
    browser: bool = False
    imessage: bool = False
    read: tuple[Path, ...] = field(default_factory=tuple)
    write: tuple[Path, ...] = field(default_factory=tuple)


def account_exists(user: str) -> bool:
    """Report whether this machine has an account by that name."""
    try:
        pwd.getpwnam(user)
    except KeyError:
        return False
    return True


def unusable_reason(user: str, owner: str) -> str | None:
    """Say why an existing account can't be chief's.

    Args:
        user: An account that exists.
        owner: The installing owner's account name.

    Returns:
        The reason, or ``None`` when chief may have it.
    """
    if user == owner:
        return f"{user} is your own account, and chief needs a separate one"
    return admin_reason(user)


def ask_auto_login(io: WizardIO, user: str, desktop: Desktop | None) -> bool:
    """Ask whether macOS is to log chief in at boot, if chief needs a desktop.

    Args:
        io: The wizard's terminal surface.
        user: Chief's account name.
        desktop: What the Mac has for chief's desktop, if chief needs one.

    Returns:
        Whether the owner said yes.
    """
    if desktop is None:
        return False
    io.say(
        "Chief starts with this Mac. But after every restart, power cut and macOS "
        "update, it can't use a browser or iMessage until its desktop is open."
    )
    io.say(
        "  no:  those two wait until you log in to this Mac as yourself. A window to "
        f"{user}'s desktop then opens: log in there and close it."
    )
    io.say(
        f"  yes: macOS logs {user} in by itself, so they come back alone. This Mac's "
        f"own screen then shows {user}'s desktop, not yours, and {user}'s password is "
        "stored on the disk."
    )
    if desktop.auto_login not in (None, user):
        io.say(
            f"       It logs {desktop.auto_login} in today. Only one account can have "
            f"that, so {user} would take its place."
        )
    answer = io.prompt(f"  Should macOS log {user} in by itself? [y/N]: ")
    return answer.strip().lower() in ("y", "yes")


def ask_password(
    io: WizardIO,
    answers: Answers,
    *,
    platform: str,
    desktop: Desktop | None,
    auto_login: bool = False,
) -> str | None:
    """Ask for chief's login password, where something needs it.

    Args:
        io: The wizard's terminal surface.
        answers: What the owner chose.
        platform: ``sys.platform`` value; Linux accounts get no password.
        desktop: What the Mac has for chief's desktop, if chief needs one.
        auto_login: Whether macOS is to log chief in at boot.

    Returns:
        The password, or ``None`` when nothing needs it.
    """
    auto_login = auto_login and desktop is not None
    if answers.choice == EXISTING:
        if not auto_login or (desktop and desktop.auto_login == answers.user):
            return None
        while True:
            password = io.prompt_secret(f"  {answers.user}'s login password: ")
            if password_works(answers.user, password):
                return password
            io.say("  macOS says that is not its password — try again.")
    if platform != "darwin":
        return None
    return _new_password(
        io, answers.user, check_apple_id=auto_login and answers.imessage
    )


def _new_password(io: WizardIO, user: str, *, check_apple_id: bool) -> str:
    while True:
        password = io.prompt_secret(
            f"  {user}'s login password (min {MIN_PASSWORD_LENGTH} chars): "
        )
        if len(password) < MIN_PASSWORD_LENGTH:
            io.say(f"  must be at least {MIN_PASSWORD_LENGTH} characters.")
            continue
        if password != io.prompt_secret("  confirm: "):
            io.say("  passwords do not match — try again.")
            continue
        if check_apple_id:
            # Only asked so it can be rejected: macOS refuses automatic login when
            # the two match, and it fails silently rather than telling you.
            apple = io.prompt_secret(
                "  chief's Apple ID password, to check it differs "
                "(never stored, empty to skip): "
            )
            conflict = password_conflict(password, apple)
            if conflict:
                io.say(f"  {conflict} — pick another login password.")
                continue
        return password


def _name(io: WizardIO, choice: str, owner: str) -> str:
    """Ask for the account name until chief can have it."""
    # The name reaches argv unquoted and is joined onto the home root, where an
    # absolute one swallows the join whole: `Path("/Users") / "/etc"` is
    # `/etc`, i.e. `sysadminctl -addUser … -home /etc`.
    while True:
        user = io.prompt(f"  account name [{DEFAULT_USER}]: ").strip() or DEFAULT_USER
        if not _ACCOUNT_NAME.match(user):
            io.say("  lowercase letters, digits, _ and - only — try again.")
        elif choice == CREATE and account_exists(user):
            io.say(f"  {user} exists already — pick another name.")
        elif choice == EXISTING and not account_exists(user):
            io.say(f"  there is no account called {user} — try again.")
        elif choice == EXISTING and (reason := unusable_reason(user, owner)):
            io.say(f"  {reason} — pick another.")
        else:
            return user


def _yes(io: WizardIO, question: str) -> bool:
    return io.prompt(f"  {question} [Y/n]: ").strip().lower() not in ("n", "no")


def _dirs(
    io: WizardIO,
    verb: str,
    home: Path,
    taken: tuple[Path, ...] = (),
    owned: tuple[tuple[Path | None, str], ...] = (),
) -> tuple[Path, ...]:
    raw = io.prompt(f"  directories chief may {verb}, space-separated (empty = none): ")
    chosen: list[Path] = []
    for token in raw.split():
        # Resolved once: this exact path is checked and planned.
        path = Path(token).expanduser().resolve()
        reason = _overlap(path, (*taken, *chosen), owned) or grant_reason(path, home)
        if reason:
            io.say(f"  skipped — {reason}")
            continue
        chosen.append(path)
    return tuple(chosen)


def _overlap(
    path: Path, granted: tuple[Path, ...], owned: tuple[tuple[Path | None, str], ...]
) -> str | None:
    """Say which granted or chief-owned path this one is, sits in, or holds."""
    # Each grant's step order only holds inside its own tree: another grant's
    # g+w pass, or the account steps opening chief's own directories, would open
    # those directories to chief before this grant's chgrp and setgid walk them.
    # Compared by inode, not spelling: macOS's disk is case-insensitive, and
    # resolve() leaves `Projects` and `projects` as two names for one tree.
    granted_advice = "already granted — grant only the outer one, in one mode"
    others = [(g, granted_advice) for g in granted]
    others += [
        (mine, f"{what} — grant something outside it")
        for mine, what in owned
        if mine is not None
    ]
    up = _identities(path)
    for other, advice in others:
        if _identity(other) in up or _identity(path) in _identities(other):
            return f"{path} overlaps {other}, {advice}"
    return None


def _identity(path: Path) -> tuple[int, int] | None:
    """Return a path's (device, inode), or None when it does not exist."""
    try:
        info = os.stat(path)
    except OSError:
        return None
    return info.st_dev, info.st_ino


def _identities(path: Path) -> set[tuple[int, int] | None]:
    """Return the identities of a path and every directory above it that exists."""
    return {_identity(p) for p in (path, *path.parents)} - {None}


def ask(
    io: WizardIO,
    *,
    platform: str,
    owner: str,
    home: Path,
    tree: Path | None = None,
    recorded: str | None = None,
) -> Answers:
    """Ask which account chief gets, what it will use, and what it may reach.

    Args:
        io: The wizard's terminal surface.
        platform: ``sys.platform`` value; only a Mac can offer iMessage.
        owner: The installing owner's account name.
        home: The owner's home directory, used to vet granted directories.
        tree: Chief's install tree, which no grant may contain or sit in.
        recorded: Chief's account when an earlier install set it up; the account
            questions are then skipped.

    Returns:
        The owner's answers.
    """
    if recorded is not None:
        io.say(f"chief already has its own account, {recorded}.")
        choice, user = EXISTING, recorded
    else:
        io.say(
            "chief runs as its own account on this computer, never as you: it can "
            "only reach the files you let it."
        )
        answer = io.prompt("  [c]reate an account, or use an [e]xisting one? [C/e]: ")
        existing = answer.strip().lower() in ("e", "existing")
        choice = EXISTING if existing else CREATE
        user = _name(io, choice, owner)
    browser = _yes(io, "Will chief use a web browser?")
    imessage = platform == "darwin" and _yes(
        io, "Will chief use iMessage? (it needs its own Apple ID)"
    )
    more = "" if recorded is None else "more "
    io.say(f"Which {more}of your directories may chief reach? Default is none.")
    owned = ((tree, "chief's install tree"),)
    read = _dirs(io, "read", home, owned=owned)
    return Answers(
        choice=choice,
        user=user,
        browser=browser,
        imessage=imessage,
        read=read,
        write=_dirs(io, "read and write", home, taken=read, owned=owned),
    )
