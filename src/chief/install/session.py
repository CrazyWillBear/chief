"""How chief gets the desktop login that iMessage and a visible browser need.

Only a Mac needs one, and only when chief uses either. Nothing can open a
desktop session from a script, so somebody logs in as chief: at install time over
Screen Sharing to this same Mac, and after a restart in a window that opens when the
owner logs in (:mod:`.window`). Or, if the owner wants that, macOS logs chief in by
itself. On an encrypted disk that waits for somebody to unlock it: over SSH, or on
the Mac's own screen by picking chief, as macOS opens the desktop of whoever
unlocks it there.

Like :mod:`.account`, the plan is data: the installer prints it before
anything runs.
"""

import base64
import subprocess
from dataclasses import dataclass

from chief.install.account import Step
from chief.install.units import Runner, default_runner

LOGIN_WINDOW = "/Library/Preferences/com.apple.loginwindow"
_KCPASSWORD = "/etc/kcpassword"
#: The fixed key every Mac scrambles that file with.
_KC_KEY = bytes.fromhex("7d895223d2bcddeaa3b91f")
#: Exists when only some accounts may use Screen Sharing: its members.
_SHARING_GROUP = "com.apple.access_screensharing"

__all__ = [
    "Desktop",
    "SessionPlan",
    "auto_login_removal",
    "auto_login_user",
    "desktop_removal_steps",
    "disk_encrypted",
    "password_conflict",
    "password_works",
    "read_desktop",
    "session_plan",
]


@dataclass(frozen=True)
class SessionPlan:
    """How chief gets a desktop session, and what stays on the human.

    Attributes:
        steps: Commands the installer runs.
        weaker: What this makes less safe on the Mac, said before anything runs.
        manual: Notes on what the human must still do.
    """

    steps: tuple[Step, ...] = ()
    weaker: tuple[str, ...] = ()
    manual: tuple[str, ...] = ()


@dataclass(frozen=True)
class Desktop:
    """What this Mac already has of what chief's desktop login needs.

    Attributes:
        encrypted: Whether the disk is; ``None`` when unknown.
        auto_login: The account macOS logs in by itself at boot, if any.
        unlocks_disk: Whether chief may already unlock an encrypted disk.
        sharing: Whether Screen Sharing is running.
        sharing_restricted: Whether only listed accounts may use it.
    """

    encrypted: bool | None
    auto_login: str | None = None
    unlocks_disk: bool = False
    sharing: bool = False
    sharing_restricted: bool = False


def disk_encrypted(platform: str, runner: Runner = default_runner) -> bool | None:
    """Read the macOS disk-encryption state from ``fdesetup status``.

    Args:
        platform: ``sys.platform`` value; anything but ``"darwin"`` is unknown.
        runner: Runs the probe command; replaceable in tests.

    Returns:
        Whether the disk is encrypted, or ``None`` when unknown (a failed call,
        unparseable output, or another platform). Callers must treat ``None`` as
        encrypted, so chief can unlock a disk that turns out to be.
    """
    if platform != "darwin":
        return None
    result = runner(["fdesetup", "status"])
    if result.returncode != 0:
        return None
    if "FileVault is On" in result.stdout:
        return True
    if "FileVault is Off" in result.stdout:
        return False
    return None


def auto_login_user(runner: Runner = default_runner) -> str | None:
    """Read which account macOS logs in by itself at boot.

    Args:
        runner: Runs the probe commands; replaceable in tests.

    Returns:
        Its name; ``None`` when there is none, or one is named with no password
        stored, which leaves the Mac at its login window.
    """
    named = runner(["defaults", "read", LOGIN_WINDOW, "autoLoginUser"])
    stored = runner(["test", "-e", _KCPASSWORD])
    if named.returncode != 0 or stored.returncode != 0:
        return None
    return named.stdout.strip() or None


def password_conflict(login_password: str, apple_id_password: str) -> str | None:
    """Flag matching login and Apple ID passwords, which break automatic login.

    Args:
        login_password: Chief's login password.
        apple_id_password: Chief's Apple ID password; empty when not given.

    Returns:
        An explanation when they match, otherwise ``None``.
    """
    if login_password and login_password == apple_id_password:
        return (
            "chief's login password must differ from its Apple ID password — "
            "macOS refuses automatic login when they match"
        )
    return None


def password_works(user: str, password: str) -> bool:
    """Try an account's login password on this Mac.

    Args:
        user: An account that exists.
        password: The password to try.

    Returns:
        Whether macOS accepts it.
    """
    done = subprocess.run(
        ["dscl", ".", "-authonly", user],
        input=f"{password}\n",
        text=True,
        capture_output=True,
        check=False,
        # With a terminal it would ask there, and ignore its stdin.
        start_new_session=True,
    )
    return done.returncode == 0


def read_desktop(user: str, runner: Runner = default_runner) -> Desktop:
    """Read what a Mac already has set up for chief's desktop login.

    Args:
        user: Chief's account name.
        runner: Runs the probe commands; replaceable in tests.

    Returns:
        The state as read.
    """
    token = runner(["sysadminctl", "-secureTokenStatus", user])
    sharing = runner(["launchctl", "print", "system/com.apple.screensharing"])
    group = runner(["dscl", ".", "-read", f"/Groups/{_SHARING_GROUP}"])
    return Desktop(
        encrypted=disk_encrypted("darwin", runner),
        auto_login=auto_login_user(runner),
        # It reports on stderr.
        unlocks_disk="ENABLED" in token.stdout + token.stderr,
        sharing=sharing.returncode == 0,
        sharing_restricted=group.returncode == 0,
    )


def session_plan(
    *,
    desktop: Desktop | None,
    user: str,
    owner: str,
    password: str | None = None,
    auto_login: bool = False,
) -> SessionPlan:
    """Choose how chief's desktop comes up on this machine.

    Args:
        desktop: What the Mac has already; ``None`` when chief needs no desktop.
        user: Chief's account name.
        owner: The installing owner, an admin of this Mac.
        password: Chief's login password; required to set up automatic login.
        auto_login: Whether macOS is to log chief in at boot.

    Returns:
        The steps, what they make weaker, and notes for the human.

    Raises:
        ValueError: Automatic login is to be set up without a password.
    """
    if desktop is None:
        return SessionPlan()
    window = (
        f'a window to {user}\'s desktop opens. Choose "Log in as yourself: {user}" '
        "and Connect, then close it"
    )
    steps = _sharing_steps(desktop, user)
    weaker = [
        "Screen Sharing is on for this whole Mac, not only for chief: anybody on "
        "your network can reach its login window",
        "two small jobs go in your own login: they open a Screen Sharing window to "
        f"{user}'s desktop when it isn't open. They run only macOS's own programs, "
        'and macOS may tell you that "nc" and "sh" can run in the background',
    ]
    if auto_login:
        steps += _auto_login_steps(desktop, user, password)
        weaker.append(
            f"{user}'s desktop is open on this Mac's own screen after a restart, for "
            f"anybody standing at it. {user}'s password is stored on the disk"
            + (
                ", which isn't encrypted: whoever takes the Mac can read it"
                if desktop.encrypted is False
                else " for that, where only root can read it"
            )
        )
        note = (
            f"after a reboot macOS logs {user} in by itself; switch to your own "
            "account from there. A macOS update can turn this off: `chief status` "
            "says so"
        )
    else:
        if desktop.auto_login == user:
            steps += (auto_login_removal(user),)
        note = (
            f"after a restart chief can't use a browser or iMessage until {user}'s "
            f"desktop is open: log in to this Mac as yourself, and {window}"
        )
    if desktop.encrypted is False or not auto_login:
        return SessionPlan(steps, tuple(weaker), (note,))
    weaker.append(f"{user}'s password unlocks this Mac's encrypted disk, as yours does")
    return SessionPlan(
        (*steps, *_disk_unlock_steps(desktop, user, owner)),
        tuple(weaker),
        (
            note,
            "the disk is encrypted, so somebody has to unlock it first. On this "
            f"Mac's own screen, pick {user}: macOS opens the desktop of whoever "
            f"unlocks it. If you picked yourself, {window}",
            "Screen Sharing can't reach that screen. From another computer, ssh to "
            "this Mac and type your password there (macOS 26 or later, with Remote "
            f"Login on); macOS then logs {user} in",
        ),
    )


def auto_login_removal(user: str) -> Step:
    """Plan ending chief's automatic login; does nothing if it has none.

    Args:
        user: Chief's account name.

    Returns:
        The step.
    """
    auto = f'"$(defaults read {LOGIN_WINDOW} autoLoginUser 2>/dev/null)"'
    return Step(
        f"stop logging {user} in at boot",
        (
            "sh",
            "-c",
            f'[ {auto} != "$0" ] || '
            f"{{ defaults delete {LOGIN_WINDOW} autoLoginUser && "
            f"rm -f {_KCPASSWORD}; }}",
            user,
        ),
        run_as="root",
    )


def desktop_removal_steps(user: str) -> tuple[Step, ...]:
    """Plan undoing a Mac's desktop setup, before the account is deleted.

    macOS keeps both after the account is gone. Each does nothing if it was never
    set up.

    Args:
        user: Chief's account name.

    Returns:
        The steps, in order.
    """
    member = f'dseditgroup -o checkmember -m "$0" {_SHARING_GROUP} >/dev/null 2>&1'
    return (
        auto_login_removal(user),
        Step(
            f"take {user} off the screen sharing list",
            (
                "sh",
                "-c",
                f'! {member} || dseditgroup -o edit -d "$0" -t user {_SHARING_GROUP}',
                user,
            ),
            run_as="root",
        ),
    )


def _sharing_steps(desktop: Desktop, user: str) -> tuple[Step, ...]:
    steps: list[Step] = []
    if not desktop.sharing:
        steps += [
            Step(
                "allow screen sharing so you can open chief's desktop",
                ("launchctl", "enable", "system/com.apple.screensharing"),
                run_as="root",
            ),
            Step(
                "start the screen-sharing service",
                (
                    "launchctl",
                    "bootstrap",
                    "system",
                    "/System/Library/LaunchDaemons/com.apple.screensharing.plist",
                ),
                run_as="root",
                fallback="turn on Screen Sharing in System Settings > General > "
                "Sharing",
            ),
        ]
    if desktop.sharing_restricted:
        steps.append(
            Step(
                f"let {user} log in over screen sharing",
                ("dseditgroup", "-o", "edit", "-a", user, "-t", "user", _SHARING_GROUP),
                run_as="root",
            )
        )
    return tuple(steps)


def _auto_login_steps(
    desktop: Desktop, user: str, password: str | None
) -> tuple[Step, ...]:
    if desktop.auto_login == user:
        return ()
    if not password:
        raise ValueError("automatic login needs chief's login password")
    return (
        Step(
            # Not `sysadminctl -autologin set`: on macOS 26 it names the account,
            # fails to store the password (error 22), and exits 0.
            f"store {user}'s password where macOS looks at boot, for root's eyes only",
            ("sh", "-c", f"umask 077; rm -f {_KCPASSWORD}; base64 -d > {_KCPASSWORD}"),
            run_as="root",
            stdin=_kcpassword(password),
        ),
        Step(
            f"log {user} in automatically at boot",
            ("defaults", "write", LOGIN_WINDOW, "autoLoginUser", user),
            run_as="root",
        ),
    )


def _kcpassword(password: str) -> str:
    """Encode a password as macOS's automatic login reads it, in base64.

    The format is scrambled, not encrypted: the file's mode is what protects it.
    """
    raw = password.encode()
    # Zeros up to the next multiple of 12, and always one, to end it.
    padded = raw.ljust(12 * (len(raw) // 12 + 1), b"\0")
    mixed = bytes(c ^ _KC_KEY[i % len(_KC_KEY)] for i, c in enumerate(padded))
    return base64.b64encode(mixed).decode()


def _disk_unlock_steps(desktop: Desktop, user: str, owner: str) -> tuple[Step, ...]:
    if desktop.unlocks_disk:
        return ()
    fallback = (
        "after a restart, unlock the disk as yourself, and log in as "
        f"{user} in the window that opens"
    )
    return (
        Step(
            # macOS asks for both passwords itself: chief's installer never holds
            # the owner's.
            f"let {user} unlock the disk (macOS asks for {user}'s password and yours)",
            (
                "sysadminctl",
                "-secureTokenOn",
                user,
                "-password",
                "-",
                "-adminUser",
                owner,
                "-adminPassword",
                "-",
            ),
            fallback=fallback,
        ),
        Step(
            f"show {user} on the screen that unlocks the disk",
            ("diskutil", "apfs", "updatePreboot", "/"),
            run_as="root",
            fallback=fallback,
        ),
    )
