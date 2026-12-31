"""Standing chief up as its own system account: ask, show the plan, run it.

``sudo`` prompts on the terminal rather than on this process's stdin, which is
what lets the whole thing work under ``curl … | bash``. Nothing here is
optional: chief never runs as its owner, so declining ends the install.
"""

import grp
import os
import pwd
import shlex
import subprocess
import sys
import tempfile
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from chief.install import look
from chief.install.account import (
    DEFAULT_GROUP,
    DEFAULT_TREE,
    DEFAULT_USER,
    AccountPlan,
    Step,
    account_plan,
    grant_steps,
)
from chief.install.account_ask import (
    CREATE,
    EXISTING,
    Answers,
    account_exists,
    ask,
    ask_auto_login,
    ask_password,
    unusable_reason,
)
from chief.install.browser import browser_steps
from chief.install.identity import (
    account_home,
    sudo_reason,
    tree_owner,
)
from chief.install.look import bullet, command, entry, error, heading, note, ok, warn
from chief.install.old_install import old_command_steps, old_service_steps
from chief.install.record import (
    chief_account,
    record_path,
    record_steps,
    record_text,
)
from chief.install.session import (
    SessionPlan,
    desktop_removal_steps,
    read_desktop,
    session_plan,
)
from chief.install.units import Runner, default_runner
from chief.install.window import (
    window_jobs,
    window_port,
    window_removal_steps,
    window_steps,
)
from chief.install.wizard_io import WizardIO

#: Runs one step for real, letting sudo talk to the terminal.
StepRunner = Callable[[Step], "subprocess.CompletedProcess[str]"]

__all__ = ["Setup", "StepFailed", "StepRunner", "run_steps", "setup_account"]


class StepFailed(RuntimeError):
    """A step the rest can't go on without failed.

    Attributes:
        shown: The failure as a terminal shows it, with the command as in the plan.
    """

    def __init__(self, reason: str, shown: str) -> None:
        """Keep both; the reason alone is what ``str()`` gives."""
        super().__init__(reason)
        self.shown = shown


def default_step_runner(step: Step) -> "subprocess.CompletedProcess[str]":
    """Run one step for real, leaving sudo free to prompt on the terminal.

    Args:
        step: The step to run.

    Returns:
        The finished process.
    """
    return subprocess.run(
        list(step.command()), input=step.stdin, text=True, check=False
    )


@dataclass(frozen=True)
class Setup:
    """The account chief ended up with, and what is left for the human.

    Attributes:
        user: The account chief runs as.
        desktop: Whether chief needs its desktop open to run.
        imessage: Whether chief will use iMessage.
        manual: Notes on what the human must still do or know.
    """

    user: str
    desktop: bool
    imessage: bool
    manual: tuple[str, ...]

    def report(self) -> str:
        """Render the facts install.sh needs.

        Returns:
            ``key=value`` lines.
        """
        return (
            f"user={self.user}\ndesktop={'yes' if self.desktop else 'no'}\n"
            f"imessage={'yes' if self.imessage else 'no'}\n"
        )


def run_steps(
    steps: tuple[Step, ...],
    io: WizardIO,
    execute: StepRunner,
    *,
    before: int = 0,
    total: int | None = None,
) -> None:
    """Run steps in order, stopping at the first that fails with no fallback.

    Args:
        steps: The steps to run.
        io: Where progress goes.
        execute: Runs each step.
        before: How many steps of the same plan ran already.
        total: How many the whole plan has; these ones when not given.

    Raises:
        StepFailed: A step without a fallback failed.
    """
    total = total or len(steps)
    for number, step in enumerate(steps, before + 1):
        count = f"{number:>{len(str(total))}} of {total}"
        io.say(look.step(count, step.description))
        result = execute(step)
        if result.returncode == 0:
            continue
        if step.fallback is None:
            told = error(
                f"step {number} of {total} failed ({result.returncode}), and the ones "
                f"after it did not run: {step.description}"
            )
            raise StepFailed(
                f"{shlex.join(step.command())} failed ({result.returncode})",
                f"{told}\n{command(step.command(), sys.stderr)}",
            )
        io.say(warn(f"That failed ({result.returncode}). Instead: {step.fallback}."))
        io.say(command(step.command()))


def setup_account(
    *,
    platform: str,
    owner: str,
    home: Path,
    io: WizardIO,
    interactive: bool,
    tree: Path = DEFAULT_TREE,
    report: Path | None = None,
    execute: StepRunner = default_step_runner,
    probe: Runner = default_runner,
) -> Setup:
    """Give chief its own account, or carry on with the one it has.

    Args:
        platform: ``sys.platform`` value.
        owner: The installing owner's account name.
        home: The owner's home directory.
        io: The wizard's terminal surface.
        interactive: Whether a human is at the terminal. If not, Linux gets the
            defaults with no questions, and a Mac is refused.
        tree: The chief checkout the account takes over.
        report: Where to write the ``key=value`` facts for install.sh, if anywhere.
        execute: Runs each step; replaceable in tests.
        probe: Runs the commands that read the Mac's state; replaceable in tests.

    Returns:
        What the install ended up with.

    Raises:
        RuntimeError: The owner declined, no account could be used, or a step
            failed; a half-built account is worse when silent.
    """
    # Resolved once: the overlap check and the account plan must name the same
    # directory, and a symlinked checkout would hide its real ancestors.
    tree = tree.resolve()
    known = chief_account(record_path(platform))
    recorded = known[0] if known else None
    if recorded is not None and (reason := unusable_reason(recorded, owner)):
        raise RuntimeError(f"chief can't keep the account it has: {reason}")
    if interactive:
        answers = ask(
            io, platform=platform, owner=owner, home=home, tree=tree, recorded=recorded
        )
    else:
        answers = _scripted_answers(platform, recorded)
    if interactive and answers.choice == EXISTING and os.getuid() != 0:
        io.say("")
        io.say(
            note(
                "sudo may ask for your own password now, the one you log in to this "
                f"computer with. It is only to look up what {answers.user} may do: "
                "nothing is changed before you have seen every step."
            )
        )
    if answers.choice == EXISTING and (reason := sudo_reason(answers.user, probe)):
        raise RuntimeError(f"chief can't have that account: {reason}")
    old_service = old_service_steps(platform, home, os.getuid())
    if old_service and not interactive:
        raise RuntimeError(
            "an older chief runs as you on this machine, and would keep chief's port: "
            "run the installer in a terminal, and it asks to stop that one"
        )
    needs_desktop = platform == "darwin" and (answers.browser or answers.imessage)
    desktop = read_desktop(answers.user, probe) if needs_desktop else None
    auto_login = ask_auto_login(io, answers.user, desktop)
    password = ask_password(
        io, answers, platform=platform, desktop=desktop, auto_login=auto_login
    )
    session = session_plan(
        desktop=desktop,
        user=answers.user,
        owner=owner,
        password=password,
        auto_login=auto_login,
    )
    if platform == "darwin" and not needs_desktop and recorded is not None:
        # An earlier install may have set it up, for answers that were yes then.
        session = SessionPlan(
            (
                *window_removal_steps(home, os.getuid()),
                *desktop_removal_steps(recorded),
            )
        )
    port = window_port(home, probe) if needs_desktop else None
    old = (*old_service, *old_command_steps(home))
    take_tree = tree_owner(tree)[0] != answers.user
    if take_tree and (closed := _closed_parent(tree)):
        # Before the tree changes hands, not after.
        raise RuntimeError(
            f"chief's account could not read {tree}: {closed} is closed to other "
            "accounts. Put chief's code somewhere open (the one-liner uses /opt/chief)"
        )
    plan = account_plan(
        platform=platform,
        owner=owner,
        create=answers.choice == CREATE,
        create_group=not _group_exists(DEFAULT_GROUP),
        password=password,
        user=answers.user,
        tree=tree,
        home=account_home(answers.user) if answers.choice == EXISTING else None,
        take_tree=take_tree,
    )
    with tempfile.TemporaryDirectory(prefix="chief-account.") as made:
        scratch = Path(made)
        # apt reads a package as its own user.
        scratch.chmod(0o755)
        return _build(
            plan,
            answers,
            platform=platform,
            session=session,
            home=home,
            port=port,
            auto_login=auto_login,
            old=old,
            replaces=bool(old_service),
            scratch=scratch,
            io=io,
            confirm=interactive,
            report=report,
            execute=execute,
        )


def _scripted_answers(platform: str, recorded: str | None) -> Answers:
    if platform == "darwin":
        raise RuntimeError(
            "setting chief up on a Mac needs your answers and your password: run "
            "the installer in a terminal, without --non-interactive"
        )
    if recorded is not None:
        return Answers(EXISTING, user=recorded)
    if account_exists(DEFAULT_USER):
        raise RuntimeError(
            f"this machine already has an account called {DEFAULT_USER}: run the "
            "installer in a terminal to use it or to pick another name"
        )
    return Answers(CREATE)


def _build(
    plan: AccountPlan,
    answers: Answers,
    *,
    platform: str,
    session: SessionPlan,
    home: Path,
    port: int | None,
    auto_login: bool,
    old: tuple[Step, ...],
    replaces: bool,
    scratch: Path,
    io: WizardIO,
    confirm: bool,
    report: Path | None,
    execute: StepRunner,
) -> Setup:
    """Show every step, and on a yes run them and seal the account record.

    ``port`` leads to chief's desktop over Screen Sharing; None when it needs none.
    """
    if port is not None:
        for label, text in window_jobs(plan.user, port).items():
            (scratch / f"{label}.plist").write_text(text)
    browser, by_hand = (
        browser_steps(platform, scratch) if answers.browser else ((), None)
    )
    record = scratch / "account"
    seal = record_steps(platform, record)
    rest = (
        *plan.rest,
        *grant_steps(group=plan.group, read=answers.read, write=answers.write),
        *_reach_checks(plan.user, (*answers.read, *answers.write)),
        *browser,
        *session.steps,
        *(window_steps(scratch, home) if port is not None else ()),
        *old,
    )
    every = (*plan.account, *seal, *rest)
    _show(every, io)
    changes = [
        *(
            (
                "the older chief that runs as you is stopped for good; its files stay "
                "in ~/.chief (docs/OPERATIONS.md says how to move them over)",
            )
            if replaces
            else ()
        ),
        *session.weaker,
        *(
            (
                "you give /bin/bash Full Disk Access, for iMessage: that counts for "
                "every account on this Mac, not only chief's",
            )
            if answers.imessage
            else ()
        ),
    ]
    if changes:
        io.say(f"\n{warn('Before you say yes, know that this also means:')}")
    for change in changes:
        io.say(bullet(change))
    if confirm:
        io.say(
            heading(
                f"Run these {len(every)} steps?",
                "With a no, nothing is changed. With a yes, sudo may ask for your own "
                "password, the one you log in to this computer with.",
            )
        )
    if confirm and io.prompt(entry("run them, y or n", "y")).strip().lower() in (
        "n",
        "no",
    ):
        raise RuntimeError(
            "stopped, and nothing was changed. Chief always runs as its own account, "
            "so it can't be installed without one"
        )
    io.say("")
    run_steps(plan.account, io, execute, total=len(every))
    # Sealed before anything else runs: a failure further on leaves a record that
    # a second run, or an uninstall, can go by.
    record.write_text(
        record_text(
            answers.choice,
            plan.user,
            _uid(plan.user),
            auto_login if port is not None else None,
        )
    )
    done = len(plan.account)
    run_steps(seal, io, execute, before=done, total=len(every))
    run_steps(rest, io, execute, before=done + len(seal), total=len(every))
    io.say(ok(f"All {len(every)} steps are done"))
    setup = Setup(
        user=plan.user,
        desktop=port is not None,
        imessage=answers.imessage,
        manual=(
            *((by_hand,) if by_hand else ()),
            *(
                (
                    f"you are in the {plan.group} group now, which shells you have "
                    "open don't know yet: log out and in to edit files chief makes",
                )
                if answers.write
                else ()
            ),
            *session.manual,
        ),
    )
    if report is not None:
        # install.sh reads this rather than parsing stdout, which is busy
        # carrying the prompts.
        report.write_text(setup.report())
    return setup


def _closed_parent(path: Path) -> Path | None:
    """Find the folder that keeps other accounts from reaching ``path``."""
    return next((p for p in path.parents if not p.stat().st_mode & 0o001), None)


def _reach_checks(user: str, granted: tuple[Path, ...]) -> tuple[Step, ...]:
    """Check that chief can get to what it was given: a home is often closed."""
    return tuple(
        Step(
            f"check that {user} can get to {path}",
            ("test", "-r", str(path)),
            run_as=user,
            fallback=f"let other accounts pass through {closed}, without listing it: "
            + shlex.join(("chmod", "o+x", str(closed)))
            if (closed := _closed_parent(path))
            else f"look at the permissions of the folders above {path}",
        )
        for path in granted
    )


def _show(steps: tuple[Step, ...], io: WizardIO) -> None:
    io.say(
        heading(
            f"What the installer will do: {len(steps)} steps",
            "Under each step is the exact command it runs. The ones that begin with "
            "sudo run as root, or as another account where it says -u.",
        )
    )
    for number, step in enumerate(steps, 1):
        io.say("\n" + look.step(f"{number:>2}", step.description))
        io.say(command(step.command()))
        if step.stdin:
            io.say(note("    (a password is passed on stdin, not shown)"))


def _uid(user: str) -> int:
    try:
        return pwd.getpwnam(user).pw_uid
    except KeyError:
        raise RuntimeError(f"the {user} account was not made: no such user") from None


def _group_exists(group: str) -> bool:
    try:
        grp.getgrnam(group)
    except KeyError:
        return False
    return True
