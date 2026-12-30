"""The ``Step`` primitive, and the account/group commands that differ by OS.

The plan (what runs, in what order) lives in :mod:`.account`; the
platform-divergent argv lives here. Both halves stay pure — nothing in this
file touches the machine.

``run_as`` says whose authority a step needs: ``None`` is the owner running the
installer, ``"root"`` escalates, and chief's own name is used for the steps that
must land in chief's home (its git identity).
"""

from dataclasses import dataclass
from pathlib import Path

from chief.install.identity import record_path

__all__ = [
    "Step",
    "create_steps",
    "group_steps",
    "record_steps",
    "remove_steps",
]


@dataclass(frozen=True)
class Step:
    """One command the installer runs, and whose authority it needs.

    Attributes:
        run_as: Account to run as; ``None`` is the installing owner.
        stdin: Text piped to the command, if any.
        fallback: What the owner does instead if the step fails; ``None`` when
            the rest can't go on without it.
    """

    description: str
    argv: tuple[str, ...]
    run_as: str | None = None
    stdin: str | None = None
    fallback: str | None = None

    def command(self) -> tuple[str, ...]:
        """Return the argv as actually invoked, escalation prefix included."""
        if self.run_as is None:
            return self.argv
        if self.run_as == "root":
            return ("sudo", *self.argv)
        return ("sudo", "-H", "-u", self.run_as, *self.argv)


def create_steps(
    platform: str, user: str, home: Path, password: str
) -> tuple[Step, ...]:
    """Plan the steps that create chief's account, never an admin one.

    Args:
        platform: ``sys.platform`` value; ``"darwin"`` selects the macOS commands.
        user: Name of the account to create.
        home: Home directory for the account.
        password: Login password for a Mac's account, passed on stdin rather than
            argv. Linux ignores it: nobody logs in there, so none is set.

    Returns:
        The steps, in order.
    """
    if platform == "darwin":
        return (
            Step(
                # Deliberately not -admin: an admin chief would be
                # root-equivalent via its shell tool.
                f"create the {user} account (non-admin)",
                (
                    "sysadminctl",
                    "-addUser",
                    user,
                    "-fullName",
                    user,
                    "-home",
                    str(home),
                    "-shell",
                    "/bin/zsh",
                    "-password",
                    "-",
                ),
                run_as="root",
                stdin=f"{password}\n",
            ),
            Step(
                "make its home, which macOS otherwise leaves to the first login",
                ("createhomedir", "-c", "-u", user),
                run_as="root",
            ),
        )
    return (
        Step(
            f"create the {user} account (no password, so nobody can log in to it)",
            (
                "useradd",
                "--create-home",
                "--home-dir",
                str(home),
                "--shell",
                "/bin/bash",
                user,
            ),
            run_as="root",
        ),
    )


def group_steps(
    platform: str, user: str, group: str, owner: str, *, create: bool = True
) -> tuple[Step, ...]:
    """Plan the steps that create the shared group and add both users to it.

    Args:
        platform: ``sys.platform`` value; ``"darwin"`` selects the macOS commands.
        user: Chief's account name.
        group: Name of the shared group.
        owner: The installing owner's account name.
        create: Create the group; ``False`` when it exists, which macOS would
            stop to ask about.

    Returns:
        The steps, in order.
    """
    if platform == "darwin":
        add = (
            Step(
                f"add {member} to the shared group",
                ("dseditgroup", "-o", "edit", "-a", member, "-t", "user", group),
                run_as="root",
            )
            for member in (user, owner)
        )
        make = Step(
            "create the shared group",
            ("dseditgroup", "-o", "create", group),
            run_as="root",
        )
        return (*((make,) if create else ()), *add)
    return (
        Step(
            "create the shared group",
            ("groupadd", "--force", group),
            run_as="root",
        ),
        *(
            Step(
                f"add {member} to the shared group",
                ("usermod", "-aG", group, member),
                run_as="root",
            )
            for member in (user, owner)
        ),
    )


# On a Mac first its login, whose programs would come back. A little patience, as
# an account with a program still running can't be deleted on Linux.
_END_PROGRAMS = """
[ "$(uname -s)" != Darwin ] || launchctl bootout "gui/$0" 2>/dev/null
pkill -KILL -u "$0"
for _ in 1 2 3 4 5 6 7 8 9 10; do
  pgrep -u "$0" >/dev/null || break
  sleep 0.5
done
"""


def remove_steps(
    platform: str, user: str, uid: int, group: str, *, gone: bool = False
) -> tuple[Step, ...]:
    """Plan the steps that delete chief's account, its home and the shared group.

    Destructive and never the default: chief's home holds its message store.

    Args:
        platform: ``sys.platform`` value; ``"darwin"`` selects the macOS commands.
        user: Name of the account to delete.
        uid: Its user id.
        group: Name of the shared group to delete.
        gone: The account is deleted already, by an uninstall that stopped there.

    Returns:
        The steps, in order.
    """
    delete: tuple[str, ...]
    ungroup: tuple[str, ...]
    if platform == "darwin":
        delete = ("sysadminctl", "-deleteUser", user, "-secure")
        ungroup = ("dseditgroup", "-o", "delete", group)
    else:
        delete = ("userdel", "--remove", user)
        ungroup = ("groupdel", "--force", group)
    account = (
        Step(
            f"end every program {user} still runs",
            ("sh", "-c", _END_PROGRAMS, str(uid)),
            run_as="root",
        ),
        Step(f"delete the {user} account and its home", delete, run_as="root"),
    )
    return (
        *(() if gone else account),
        Step(
            "delete the shared group",
            ungroup,
            run_as="root",
            fallback=f"nothing, if the {group} group is gone already",
        ),
    )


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
