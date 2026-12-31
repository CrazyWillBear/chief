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
from chief.install.look import bullet, entry, heading, ok, warn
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
        heading(
            f"Should macOS log {user} in by itself?",
            "Chief starts with this Mac. But after every restart, power cut and macOS "
            "update, it can't use a browser or iMessage until its desktop is open.",
        )
    )
    io.say(
        bullet(
            "No: those two wait until you log in to this Mac as yourself. A window to "
            f"{user}'s desktop then opens: log in there and close it."
        )
    )
    io.say(
        bullet(
            f"Yes: macOS logs {user} in by itself, so they come back alone. This Mac's "
            f"own screen then shows {user}'s desktop, not yours, and {user}'s password "
            "is stored on the disk."
        )
    )
    if desktop.auto_login not in (None, user):
        io.say(
            warn(
                f"macOS logs {desktop.auto_login} in today. Only one account can have "
                f"that, so with a yes {user} would take its place."
            )
        )
    answer = io.prompt(entry(f"log {user} in by itself, y or n", "n"))
    taken = answer.strip().lower() in ("y", "yes")
    io.say(ok(f"Log {user} in by itself: {'yes' if taken else 'no'}"))
    return taken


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
        io.say(
            heading(
                f"What is {answers.user}'s login password?",
                f"macOS needs it to log {answers.user} in by itself. Not your own "
                "password. Nothing shows as you type.",
            )
        )
        while True:
            password = io.prompt_secret(entry(f"{answers.user}'s login password"))
            if password_works(answers.user, password):
                io.say(ok("macOS accepts it"))
                return password
            io.say(warn("macOS says that is not its password. Try again."))
    if platform != "darwin":
        return None
    return _new_password(
        io, answers.user, check_apple_id=auto_login and answers.imessage
    )


def _new_password(io: WizardIO, user: str, *, check_apple_id: bool) -> str:
    io.say(
        heading(
            f"Choose a login password for the {user} account",
            "It is what logs that account in to this Mac, so not your own password. "
            f"At least {MIN_PASSWORD_LENGTH} characters. Nothing shows as you type.",
        )
    )
    while True:
        password = io.prompt_secret(entry(f"{user}'s new login password"))
        if len(password) < MIN_PASSWORD_LENGTH:
            io.say(warn(f"It must be at least {MIN_PASSWORD_LENGTH} characters."))
            continue
        if password != io.prompt_secret(entry("the same again")):
            io.say(warn("Those two are not the same. Try again."))
            continue
        if check_apple_id:
            # Only asked so it can be rejected: macOS refuses automatic login when
            # the two match, and it fails silently rather than telling you.
            apple = io.prompt_secret(
                entry(
                    "chief's Apple ID password, to check it differs (never stored)",
                    "skip",
                )
            )
            conflict = password_conflict(password, apple)
            if conflict:
                io.say(warn(f"{conflict}. Pick another login password."))
                continue
        io.say(ok("Login password chosen"))
        return password


def _name(io: WizardIO, choice: str, owner: str) -> str:
    """Ask for the account name until chief can have it."""
    # The name reaches argv unquoted and is joined onto the home root, where an
    # absolute one swallows the join whole: `Path("/Users") / "/etc"` is
    # `/etc`, i.e. `sysadminctl -addUser … -home /etc`.
    while True:
        user = io.prompt(entry("account name", DEFAULT_USER)).strip() or DEFAULT_USER
        if not _ACCOUNT_NAME.match(user):
            io.say(warn("Only lowercase letters, digits, _ and -. Try again."))
        elif choice == CREATE and account_exists(user):
            io.say(warn(f"{user} exists already. Pick another name."))
        elif choice == EXISTING and not account_exists(user):
            io.say(warn(f"There is no account called {user}. Try again."))
        elif choice == EXISTING and (reason := unusable_reason(user, owner)):
            io.say(warn(f"{reason}. Pick another."))
        else:
            return user


def _yes(io: WizardIO, what: str) -> bool:
    answer = io.prompt(entry(f"{what}, y or n", "y"))
    taken = answer.strip().lower() not in ("n", "no")
    io.say(ok(f"{what}: {'yes' if taken else 'no'}"))
    return taken


def _dirs(
    io: WizardIO,
    verb: str,
    home: Path,
    taken: tuple[Path, ...] = (),
    owned: tuple[tuple[Path | None, str], ...] = (),
) -> tuple[Path, ...]:
    raw = io.prompt(entry(f"folders to {verb}", "none"))
    chosen: list[Path] = []
    for token in raw.split():
        # Resolved once: this exact path is checked and planned.
        path = Path(token).expanduser().resolve()
        reason = _overlap(path, (*taken, *chosen), owned) or grant_reason(path, home)
        if reason:
            io.say(warn(f"Skipped: {reason}"))
            continue
        chosen.append(path)
    io.say(ok(f"Folders to {verb}: {', '.join(map(str, chosen)) or 'none'}"))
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
        io.say("")
        io.say(ok(f"Chief already has its own account: {recorded}"))
        choice, user = EXISTING, recorded
    else:
        io.say(
            heading(
                "Which account should chief run as?",
                "Chief runs as its own account on this computer, never as you: it can "
                "only reach the files you let it.",
            )
        )
        answer = io.prompt(entry("c for a new one, e for an existing one", "c"))
        existing = answer.strip().lower() in ("e", "existing")
        choice = EXISTING if existing else CREATE
        user = _name(io, choice, owner)
        io.say(ok(f"{'An existing' if existing else 'A new'} account: {user}"))
    io.say(heading("Will chief use a web browser?"))
    browser = _yes(io, "Web browser")
    imessage = platform == "darwin"
    if imessage:
        io.say(heading("Will chief use iMessage?", "It needs its own Apple ID."))
        imessage = _yes(io, "iMessage")
    more = "" if recorded is None else "more "
    io.say(
        heading(
            f"Which {more}of your folders may chief reach?",
            "Type their full paths, with a space between two. First the ones it may "
            "only read, then the ones it may also change.",
        )
    )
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
