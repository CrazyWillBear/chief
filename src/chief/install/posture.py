"""The boot check: what chief's login posture actually is right now.

macOS automatic login is documented to break silently after an OS update, and
a graphical session is the thing Messages delivers into — so the state has to
be visible rather than inferred from chief going quiet. Read on demand (the
web UI polls it, ``chief status`` prints it) rather than kept by a background
loop: none of these probes is expensive and there is no state worth holding.
"""

from dataclasses import dataclass

from chief.install.session import LOGIN_WINDOW, disk_encrypted
from chief.install.units import LAUNCHD_DAEMON, Runner, default_runner

NOT_APPLICABLE = "n/a"
UNKNOWN = "unknown"
OFF = "off"
ON = "on"
PRESENT = "present"
ABSENT = "absent"

__all__ = ["Posture", "read_posture"]


@dataclass(frozen=True)
class Posture:
    """Disk encryption, automatic login and session presence, as read.

    Attributes:
        user: The account the posture is for.
        encryption: ``on``, ``off``, ``unknown`` or ``n/a``.
        auto_login: The auto-login user, ``off``, or ``n/a``.
        session: ``present``, ``absent`` or ``n/a``.
    """

    user: str
    encryption: str
    auto_login: str
    session: str

    def problems(self) -> tuple[str, ...]:
        """List everything about this posture that will cost chief its session.

        Returns:
            One message per problem; empty when the posture is healthy.
        """
        found = []
        if self.session == ABSENT:
            found.append(
                f"{self.user} is not logged in to its desktop — iMessage and the "
                "browser need it"
            )
        if self.encryption == OFF and self.auto_login != self.user:
            found.append(
                f"automatic login is not set to {self.user} — a reboot leaves "
                "chief with no session"
            )
        # UNKNOWN counts as ON here for the same reason session_plan treats it
        # that way: an auto-login macOS is silently ignoring must not read ok.
        if self.encryption in (ON, UNKNOWN) and self.auto_login == self.user:
            found.append(
                "automatic login is set but the disk is encrypted — "
                f"macOS ignores it; pick {self.user} when you unlock the disk"
            )
        return tuple(found)

    def summary(self) -> str:
        """Join the problems into one line.

        Returns:
            The problems separated by semicolons, or ``"ok"``.
        """
        return "; ".join(self.problems()) or "ok"


def read_posture(
    *, platform: str, user: str, uid: int, runner: Runner = default_runner
) -> Posture:
    """Probe the machine's login posture; all n/a where chief needs no desktop.

    Args:
        platform: ``sys.platform`` value.
        user: The account to probe.
        uid: That account's uid, for its launchd GUI domain.
        runner: Runs the probe commands; replaceable in tests.

    Returns:
        The posture as read.
    """
    if platform != "darwin" or LAUNCHD_DAEMON.exists():
        return Posture(user, NOT_APPLICABLE, NOT_APPLICABLE, NOT_APPLICABLE)
    encrypted = disk_encrypted(platform, runner)
    auto = runner(["defaults", "read", LOGIN_WINDOW, "autoLoginUser"])
    # A GUI domain only exists once someone has actually logged in as that uid.
    session = runner(["launchctl", "print", f"gui/{uid}"])
    return Posture(
        user=user,
        encryption=UNKNOWN if encrypted is None else (ON if encrypted else OFF),
        auto_login=(auto.stdout.strip() if auto.returncode == 0 else "") or OFF,
        session=PRESENT if session.returncode == 0 else ABSENT,
    )
