"""The boot check: what chief's login posture actually is right now.

macOS automatic login is documented to break silently after an OS update, and
a graphical session is the thing Messages delivers into — so the state has to
be visible rather than inferred from chief going quiet. Read on demand (the
web UI polls it, ``chief status`` prints it) rather than kept by a background
loop: none of these probes is expensive and there is no state worth holding.
"""

from dataclasses import dataclass

from chief.install.identity import auto_login_wanted, record_path
from chief.install.session import auto_login_user, disk_encrypted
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
        auto_login: The account macOS logs in at boot, ``off``, or ``n/a``.
        session: ``present``, ``absent`` or ``n/a``.
        wants_auto_login: Whether the owner asked macOS to log chief in at boot.
    """

    user: str
    encryption: str
    auto_login: str
    session: str
    wants_auto_login: bool = False

    def problems(self) -> tuple[str, ...]:
        """List everything about this posture that will cost chief its session.

        Returns:
            One message per problem; empty when the posture is healthy.
        """
        found = []
        if self.session == ABSENT:
            found.append(
                f"{self.user}'s desktop isn't open, and chief is off until it is: log "
                f"in to this Mac as yourself, and log in as {self.user} in the window "
                "that opens. If none opens, connect to this Mac over Screen Sharing "
                f"from another computer and log in as {self.user}"
            )
        if self.wants_auto_login and self.auto_login != self.user:
            found.append(
                f"macOS no longer logs {self.user} in by itself, as you asked it to "
                "(an update can turn that off) — run the installer again to set it"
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
    # A GUI domain only exists once someone has actually logged in as that uid.
    session = runner(["launchctl", "print", f"gui/{uid}"])
    return Posture(
        user=user,
        encryption=UNKNOWN if encrypted is None else (ON if encrypted else OFF),
        auto_login=auto_login_user(runner) or OFF,
        session=PRESENT if session.returncode == 0 else ABSENT,
        wants_auto_login=auto_login_wanted(record_path(platform)),
    )
