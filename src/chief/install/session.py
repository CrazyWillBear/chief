"""How chief gets the desktop login that iMessage and a visible browser need.

Only a Mac needs one, and only when chief uses either. Nothing can open a
desktop session from a script, so somebody logs in as chief once: at install
time over Screen Sharing to this same Mac. After a reboot it depends on the
disk. Not encrypted: macOS logs chief in by itself. Encrypted: whoever unlocks
the disk picks chief there, which opens chief's desktop with that one password.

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
    "LOGIN_WINDOW",
    "Desktop",
    "SessionPlan",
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
        manual: Notes on what the human must still do.
    """

    steps: tuple[Step, ...]
    manual: tuple[str, ...]


@dataclass(frozen=True)
class Desktop:
    """What this Mac already has of what chief's desktop login needs.

    Attributes:
        encrypted: Whether the disk is; ``None`` when unknown.
        sharing: Whether Screen Sharing is running.
        sharing_restricted: Whether only listed accounts may use it.
        logs_in_alone: Whether macOS already logs chief in, or already lets it
            unlock the disk, whichever this disk calls for.
    """

    encrypted: bool | None
    sharing: bool = False
    sharing_restricted: bool = False
    logs_in_alone: bool = False


def disk_encrypted(platform: str, runner: Runner = default_runner) -> bool | None:
    """Read the macOS disk-encryption state from ``fdesetup status``.

    Args:
        platform: ``sys.platform`` value; anything but ``"darwin"`` is unknown.
        runner: Runs the probe command; replaceable in tests.

    Returns:
        Whether the disk is encrypted, or ``None`` when unknown (a failed call,
        unparseable output, or another platform). Callers must treat ``None`` as
        encrypted: automatic login on an encrypted disk silently does nothing.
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
    encrypted = disk_encrypted("darwin", runner)
    if encrypted is False:
        auto = runner(["defaults", "read", LOGIN_WINDOW, "autoLoginUser"])
        alone = auto.returncode == 0 and auto.stdout.strip() == user
    else:
        token = runner(["sysadminctl", "-secureTokenStatus", user])
        # It reports on stderr.
        alone = "ENABLED" in token.stdout + token.stderr
    sharing = runner(["launchctl", "print", "system/com.apple.screensharing"])
    group = runner(["dscl", ".", "-read", f"/Groups/{_SHARING_GROUP}"])
    return Desktop(
        encrypted=encrypted,
        sharing=sharing.returncode == 0,
        sharing_restricted=group.returncode == 0,
        logs_in_alone=alone,
    )


def session_plan(
    *, desktop: Desktop | None, user: str, owner: str, password: str | None = None
) -> SessionPlan:
    """Choose how chief's desktop comes up on this machine.

    Args:
        desktop: What the Mac has already; ``None`` when chief needs no desktop.
        user: Chief's account name.
        owner: The installing owner, an admin of this Mac.
        password: Chief's login password; required to set up automatic login.

    Returns:
        The steps, and notes for the human.

    Raises:
        ValueError: Automatic login is to be set up without a password.
    """
    if desktop is None:
        return SessionPlan((), ())
    sharing = _sharing_steps(desktop, user)
    if desktop.encrypted is False:
        return SessionPlan(
            (*sharing, *_auto_login_steps(desktop, user, password)),
            (
                f"after a reboot macOS logs {user} in by itself; switch to your own "
                "account from there. A macOS update can turn this off: "
                "`chief status` says so",
            ),
        )
    return SessionPlan(
        (*sharing, *_disk_unlock_steps(desktop, user, owner)),
        (
            f"after a reboot, pick {user} on the screen that unlocks the disk. Its "
            "desktop opens and chief starts; then switch to your own account. If "
            "you unlocked it as yourself, open Screen Sharing to vnc://127.0.0.1 "
            f"and log in as {user}",
            "Screen Sharing can't reach the screen that unlocks the disk. From "
            "another computer, ssh to this Mac and type your password there (macOS "
            "26 or later, with Remote Login on), then log in as "
            f"{user} over Screen Sharing",
        ),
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
    auto = f'"$(defaults read {LOGIN_WINDOW} autoLoginUser 2>/dev/null)"'
    member = f'dseditgroup -o checkmember -m "$0" {_SHARING_GROUP} >/dev/null 2>&1'
    return (
        Step(
            f"stop logging {user} in at boot",
            (
                "sh",
                "-c",
                f'[ {auto} != "$0" ] || '
                f"{{ sysadminctl -autologin off && rm -f {_KCPASSWORD}; }}",
                user,
            ),
            run_as="root",
        ),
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
    if desktop.logs_in_alone:
        return ()
    if not password:
        raise ValueError("automatic login needs chief's login password")
    return (
        Step(
            # Not `sysadminctl -autologin set`: on macOS 26 it names the account,
            # fails to store the password (error 22), and exits 0.
            "store it where macOS looks at boot, for root's eyes only",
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
    if desktop.logs_in_alone:
        return ()
    fallback = (
        "after a reboot, unlock the disk as yourself, then open Screen Sharing to "
        f"vnc://127.0.0.1 and log in as {user}"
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
