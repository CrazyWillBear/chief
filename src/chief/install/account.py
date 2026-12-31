"""What the installer must run to give chief its own system account.

A pure plan: each step is a description plus the exact argv, so the tests pin
every generated command byte-for-byte and the installer can print the whole
plan before touching the machine. Passwords never appear in argv — they travel
in ``stdin``, the one field the pinned commands do not carry.

``run_as`` says whose authority a step needs: ``None`` is the owner running the
installer, ``"root"`` escalates, and chief's own name is used for the steps that
must land in chief's home (its git identity).
"""

from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path

DEFAULT_USER = "chief"
DEFAULT_GROUP = "chief"
DEFAULT_TREE = Path("/opt/chief")
DEFAULT_EMAIL = "chief@localhost"

__all__ = [
    "DEFAULT_EMAIL",
    "DEFAULT_GROUP",
    "DEFAULT_TREE",
    "DEFAULT_USER",
    "AccountPlan",
    "Step",
    "account_plan",
    "create_steps",
    "default_home",
    "grant_steps",
    "group_steps",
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


@dataclass(frozen=True)
class AccountPlan:
    """The account chief will run as, and every step to get there.

    Attributes:
        account: The commands that make the account; none for an existing one. The
            account record is sealed right after them, once the uid is known.
        rest: Every other command, in order.
    """

    user: str
    group: str
    home: Path
    account: tuple[Step, ...]
    rest: tuple[Step, ...]


def default_home(platform: str, user: str) -> Path:
    """Guess where an account's home directory lives.

    Args:
        platform: ``sys.platform`` value; ``"darwin"`` uses ``/Users``.
        user: The account name.

    Returns:
        ``/Users/<user>`` on macOS, otherwise ``/home/<user>``.
    """
    return Path("/Users" if platform == "darwin" else "/home") / user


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


def _tree_steps(tree: Path, user: str, group: str) -> tuple[Step, ...]:
    # The owner changes hands last: from then on chief could swap what root's
    # recursive pass is about to touch.
    return (
        Step(
            "delete the Python environment your account made there, if any",
            ("rm", "-rf", str(tree / ".venv")),
            run_as="root",
        ),
        Step(
            f"let everyone read {tree}, and only its owner change it",
            ("chmod", "-R", "u+rwX,go+rX,go-w", str(tree)),
            run_as="root",
        ),
        Step(
            f"give {tree} to chief",
            ("chown", "-R", f"{user}:{group}", str(tree)),
            run_as="root",
        ),
    )


def _git_steps(user: str, email: str) -> tuple[Step, ...]:
    set_if_unset = (
        'git config --global "$0" >/dev/null || git config --global "$0" "$1"'
    )
    return tuple(
        Step(
            f"give chief a git {key}, if it has none (git commits fail without one)",
            ("sh", "-c", set_if_unset, f"user.{key}", value),
            run_as=user,
        )
        for key, value in (("name", user), ("email", email))
    )


def grant_steps(
    *,
    group: str = DEFAULT_GROUP,
    read: Sequence[Path] = (),
    write: Sequence[Path] = (),
) -> tuple[Step, ...]:
    """Plan the group permissions for the owner directories chief may reach.

    Read grants stop at ``g+rX``; write grants add ``g+w`` and the setgid bit
    so files chief creates stay in the shared group. No step follows a link
    met while walking.

    Args:
        group: The shared group to grant to.
        read: Directories chief may read.
        write: Directories chief may read and write.

    Returns:
        The steps, in order.
    """
    steps: list[Step] = []
    for path in read:
        steps += [
            _regroup(group, path, "read"),
            Step(
                f"apply read permissions to {path}",
                ("chmod", "-R", "g+rX", str(path)),
                run_as="root",
            ),
        ]
    for path in write:
        # chmod follows a symlink named as its argument, so nothing may turn
        # chief-writable while root still has paths under it to visit: setgid
        # while no directory is writable yet, then g+w bottom-up (-depth), so a
        # directory opens only once everything inside it is done.
        steps += [
            _regroup(group, path, "write"),
            Step(
                f"keep new files under {path} in the shared group",
                ("find", str(path), "-type", "d", "-exec", "chmod", "g+s", "{}", "+"),
                run_as="root",
            ),
            Step(
                f"apply write permissions to {path}, deepest first",
                (
                    "find",
                    str(path),
                    "-depth",
                    "!",
                    "-type",
                    "l",
                    "-exec",
                    "chmod",
                    "g+rwX",
                    "{}",
                    "+",
                ),  # fmt: skip
                run_as="root",
            ),
        ]
    return tuple(steps)


def _regroup(group: str, path: Path, verb: str) -> Step:
    """Give the tree to the group, links themselves rather than their targets."""
    return Step(
        f"let chief {verb} {path}",
        ("chgrp", "-R", "-P", "-h", group, str(path)),
        run_as="root",
    )


def account_plan(
    *,
    platform: str,
    owner: str,
    create: bool = True,
    create_group: bool = True,
    password: str | None = None,
    user: str = DEFAULT_USER,
    group: str = DEFAULT_GROUP,
    tree: Path = DEFAULT_TREE,
    home: Path | None = None,
    email: str = DEFAULT_EMAIL,
    take_tree: bool = True,
) -> AccountPlan:
    """Plan every step to stand chief up as its own user.

    Args:
        platform: ``sys.platform`` value: ``"darwin"`` or ``"linux"``.
        owner: The installing owner's account name.
        create: Create the account; ``False`` installs into one that exists.
        create_group: Create the group; ``False`` when it exists already.
        password: Login password for the new account; required to create one on
            a Mac.
        user: Chief's account name.
        group: The group chief shares with the owner, for the owner's directories
            it may reach.
        tree: The chief checkout the account takes over.
        home: The account's home; defaults to the platform's usual place.
        email: Git email for chief's commits.
        take_tree: Hand the tree to chief with root's recursive chown/chmod.
            ``False`` when chief already owns it: there is nothing to hand
            over, and chief could have planted a hard link or symlink for the
            recursive pass to follow (#323).

    Returns:
        The plan, with its steps in order.

    Raises:
        ValueError: The platform is unsupported, or a Mac's account has no
            password.
    """
    if platform not in ("darwin", "linux"):
        raise ValueError(f"unsupported platform: {platform!r}")
    if create and platform == "darwin" and not password:
        raise ValueError("creating an account on a Mac needs a password")
    resolved_home = home or default_home(platform, user)
    return AccountPlan(
        user=user,
        group=group,
        home=resolved_home,
        account=(
            create_steps(platform, user, resolved_home, password or "")
            if create
            else ()
        ),
        rest=(
            *group_steps(platform, user, group, owner, create=create_group),
            *(_tree_steps(tree, user, group) if take_tree else ()),
            *_git_steps(user, email),
        ),
    )
