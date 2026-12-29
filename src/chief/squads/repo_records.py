"""What git's worktree records say would be lost, or is in use, before a remake."""

import os
from collections.abc import Callable, Iterator
from pathlib import Path

from chief.squads.text import SquadError
from chief.tools.nofollow import read_no_link

#: How ``git show-ref --exists`` ends for a missing ref; it fails otherwise with 1.
_REF_MISSING = 2


class GitExitError(SquadError):
    """Git ended by itself with a failure."""

    def __init__(self, message: str, code: int) -> None:
        """Keep git's exit code beside the message.

        Args:
            message: What to tell whoever asked.
            code: Git's exit code.
        """
        super().__init__(message)
        self.code = code


class RepoRecords:
    """Refuses to remake a worktree whose records still matter."""

    def __init__(
        self, out: Callable[..., str], elsewhere: Callable[[Path, str], bool]
    ) -> None:
        """Bind to the walled-off git.

        Args:
            out: Runs one git command in a folder and returns what it printed.
            elsewhere: Tells whether a branch of the repo holds a commit.
        """
        self._out = out
        self._elsewhere = elsewhere

    def check(self, repo: Path, folder: Path, branch: str) -> None:
        """Refuse a remake that would lose work or check a branch out twice.

        Args:
            repo: The repository's top folder.
            folder: The worktree's lost folder.
            branch: The worktree's branch.

        Raises:
            SquadError: If the branch is in use in another checkout, only git's
                record of the lost folder names some commits, or the records
                can't be read.
        """
        self._check_listed(repo, folder, branch)
        where = ("--path-format=absolute", "--git-path", "worktrees")
        records = Path(self._out(repo, "rev-parse", *where))
        try:
            _check_rebased(records.parent, "the repo's main checkout", branch)
            for record, made_for in _linked(records):
                if made_for == str(folder):
                    self._check_stashed(repo, record, folder)
                else:
                    # Quoted: a forged record's path could add lines to chief's mail.
                    _check_rebased(record, repr(made_for), branch)
        except OSError as error:
            raise SquadError(
                f"could not read git's records of {repo}'s worktrees: {error}"
            ) from error

    def _check_listed(self, repo: Path, folder: Path, branch: str) -> None:
        """Refuse a branch in use elsewhere, or commits only a lost HEAD holds."""
        for record in self._out(repo, "worktree", "list", "--porcelain").split("\n\n"):
            where, *about = record.splitlines()
            lost = where == f"worktree {folder}"
            if not lost and f"branch refs/heads/{branch}" in about:
                # A forced add would check it out a second time.
                raise SquadError(
                    f"{branch} is checked out in {where.removeprefix('worktree ')}; "
                    "switch to another branch there first"
                )
            if lost and "detached" in about:
                tip = about[0].removeprefix("HEAD ")
                # All zeros: git was killed before it wrote the new worktree's HEAD.
                if tip.strip("0") and not self._elsewhere(repo, tip):
                    raise SquadError(
                        f"{folder} had commits on no branch, up to {tip}; "
                        "put a branch on that commit first"
                    )

    def _check_stashed(self, repo: Path, record: Path, folder: Path) -> None:
        """Refuse when a rebase or merge there set uncommitted changes aside."""
        common = record.parent.parent
        stashes = [
            ("rebase", str(stash.relative_to(common)))
            for stash in record.glob("rebase-*/autostash")
        ]
        merge = f"worktrees/{record.name}/MERGE_AUTOSTASH"
        # A reftable repo has it in no file, so only git can say; git before 2.43
        # has no show-ref --exists, and a files repo never needs to ask it.
        in_tables = (common / "reftable").is_dir() and self._has_ref(repo, merge)
        if os.path.lexists(common / merge) or in_tables:
            stashes.append(("merge", merge))
        for doing, name in stashes:
            # Left to the walled-off git to read: it may link to a secret.
            if not self._elsewhere(repo, name):
                raise SquadError(
                    f"{folder} was in the middle of a {doing}, with uncommitted "
                    f"changes stashed as {name}; put a branch on that commit first"
                )

    def _has_ref(self, repo: Path, name: str) -> bool:
        """Tell whether a ref exists; one that git can't look up is an error."""
        try:
            self._out(repo, "show-ref", "--exists", name)
        except GitExitError as error:
            if error.code == _REF_MISSING:
                return False
            raise
        return True


def _linked(records: Path) -> Iterator[tuple[Path, str]]:
    """Each linked worktree's record, and the folder it was made for."""
    for gitdir in records.glob("*/gitdir"):
        record = gitdir.parent
        # Its path may be relative to the record.
        dot_git = record / os.fsdecode(read_no_link(gitdir).strip())
        yield record, os.path.dirname(os.path.normpath(dot_git))


def _check_rebased(record: Path, where: str, branch: str) -> None:
    """Refuse a branch being rebased there, which git lists as detached."""
    for head in record.glob("rebase-*/head-name"):
        if read_no_link(head).strip() == os.fsencode(f"refs/heads/{branch}"):
            raise SquadError(
                f"{branch} is being rebased in {where}; finish or abort that, "
                "then switch to another branch there first"
            )
