"""Which git worktrees a squad's sessions have, kept in step with who is in it.

:meth:`Worktrees.sync` runs for a squad after every change to it, and for each
squad at boot. It compares the rows with the squad, so joining, leaving, a new
repo and a deleted session or squad all take the one path.
"""

import asyncio
import logging
import os
import re
from collections import defaultdict
from collections.abc import Awaitable, Callable, Sequence
from pathlib import Path
from typing import NamedTuple

from chief.gitrun import GitClosedError
from chief.persistence.squads import Squad, SquadStore
from chief.persistence.worktrees import Worktree, WorktreeStore
from chief.squads.repo_git import GitTimeoutError, RepoGit
from chief.squads.text import WEB_PREFIX, SquadError, short_name, short_names
from chief.tools.files import is_within
from chief.tools.nofollow import real_path

logger = logging.getLogger(__name__)

#: Under the instance, and never in its history (``instance_repo.IGNORED``).
_WORKTREES_DIR = "worktrees"
_NOTE_CHARS = 500
#: Room for a ``-2`` and git's ``.lock`` in a 255-byte file name.
_SLUG_CHARS = 60


def landing_note(text: str) -> str:
    """Tidy the note on how a squad's work lands.

    Args:
        text: The note as given.

    Returns:
        It on one line.

    Raises:
        SquadError: If it is too long to repeat in every prompt.
    """
    note = " ".join(text.split())
    if len(note) > _NOTE_CHARS:
        raise SquadError(f"the landing note is over {_NOTE_CHARS} characters")
    return note


def _slug(name: str) -> str:
    """Make a name safe as one part of a branch and of a path."""
    return re.sub(r"[^\w-]+", "-", name)[:_SLUG_CHARS].strip("-") or "session"


class _Seat(NamedTuple):
    """A session that should have a worktree of a squad's repo."""

    squad_key: str
    repo: str
    thread_key: str


class Worktrees:
    """Gives squad sessions their worktrees and settles those left behind."""

    def __init__(
        self,
        squads: SquadStore,
        store: WorktreeStore,
        git: RepoGit,
        root: Path,
        forbidden: Sequence[Path],
        tell: Callable[[str, str], Awaitable[None]],
    ) -> None:
        """Wire the worktrees.

        Args:
            squads: Says who is in which squad.
            store: Holds the worktrees made.
            git: Runs git in the sandbox.
            root: The instance dir.
            forbidden: Folders no squad's repo may be in, or hold.
            tell: ``(leader, text)``: writes to a leader.
        """
        self._squads = squads
        self._store = store
        self._git = git
        self._folder = real_path(root) / _WORKTREES_DIR
        self._forbidden = tuple(forbidden)
        self._tell = tell
        #: By ``Squad.key``: git may take minutes, and holds up only its own squad.
        self._locks: defaultdict[str, asyncio.Lock] = defaultdict(asyncio.Lock)
        #: Not tried again until the repo is set again or the session rejoins.
        self._failed: defaultdict[str, set[_Seat]] = defaultdict(set)
        #: Squads whose next :meth:`sync` tries the failed ones again.
        self._retry: set[str] = set()
        #: By folder name, so two sessions never pick the same free name.
        # ponytail: squads whose names make one folder name wait for each other's
        # repo; reserve the names instead if that ever happens.
        self._naming: defaultdict[str, asyncio.Lock] = defaultdict(asyncio.Lock)
        self._leftovers: set[asyncio.Task[None]] = set()

    async def start(self) -> None:
        """Begin on what the last process left undone, without waiting for it."""
        keys = {made.squad_key for made in await self._store.all()}
        keys |= {squad.key for squad in await self._squads.all() if squad.repo}
        self._leftovers = {asyncio.create_task(self.sync(key)) for key in keys}

    async def aclose(self) -> None:
        """Stop what :meth:`start` began, and any git still running."""
        for task in self._leftovers:
            task.cancel()
        self._git.close()  # a cancelled task leaves its git running in a thread
        await asyncio.gather(*self._leftovers, return_exceptions=True)

    async def check(self, path: str) -> str:
        """Vet a squad's repo.

        Args:
            path: A folder in it, absolute or under ``~``.

        Returns:
            The repo's top folder.

        Raises:
            SquadError: If it is not a git repo with a commit, or overlaps
                chief's code, the instance or a blocked path.
        """
        if not path.isprintable():
            raise SquadError("a repo's path can't hold control characters")
        folder = Path(os.path.expanduser(path))
        if not folder.is_absolute():
            raise SquadError(f"give the repo's full path, not {path}")
        self._allow(folder)  # before git reads anything there
        top, common = await asyncio.to_thread(self._git.inspect, folder)
        self._allow(top)
        self._allow(common)
        return str(real_path(top))

    def _allow(self, folder: Path) -> None:
        if is_within(folder, self._forbidden) or any(
            is_within(kept, (folder,)) for kept in self._forbidden
        ):
            raise SquadError(
                f"{folder} can't be a squad's repo: it overlaps chief's own code or "
                "instance, or a blocked path. Use a clone somewhere else"
            )

    async def hand_over(self, squad_key: str, thread_key: str) -> None:
        """Choose who hears about a squad's worktrees once it is gone.

        Args:
            squad_key: The squad (``Squad.key``).
            thread_key: The session to tell instead of the leader.
        """
        await self._store.set_leader(squad_key, thread_key)

    def retry(self, squad_key: str) -> None:
        """Let the next :meth:`sync` try a squad's failed worktrees again.

        Args:
            squad_key: The squad (``Squad.key``).
        """
        # Only noted: a sync still running may be about to record more failures.
        self._retry.add(squad_key)

    async def sync(self, squad_key: str) -> None:
        """Settle a squad's worktrees whose session left, and make the missing ones.

        A call that finds another at work on the squad waits, then looks for itself,
        so what the caller changed is done on return. What fails is told to the
        leader once; an unexpected error is logged, as the change that led here is
        already stored.

        Args:
            squad_key: The squad (``Squad.key``), which may be gone.
        """
        async with self._locks[squad_key]:
            try:
                await self._sync(squad_key)
            except GitClosedError:
                return  # chief is stopping; the next boot takes it on
            except Exception:
                logger.exception("failed to update squad %s's worktrees", squad_key)

    async def _sync(self, squad_key: str) -> None:
        squad = next((s for s in await self._squads.all() if s.key == squad_key), None)
        seats = _seats(squad) if squad else []
        if squad:
            await self._store.set_leader(squad_key, squad.leader)
        if retrying := squad_key in self._retry:
            self._retry.discard(squad_key)
            self._failed.pop(squad_key, None)
        self._failed[squad_key] &= set(seats)
        served: set[_Seat] = set()
        lost: dict[_Seat, Worktree] = {}
        for made in await self._store.all():
            if made.squad_key != squad_key:
                continue
            seat = _Seat(squad_key, made.repo, made.thread_key)
            if seat not in seats:
                await self._settle(made)
            elif retrying and not os.path.lexists(made.path):
                lost[seat] = made
            else:
                served.add(seat)
        skip = served | self._failed[squad_key]
        missing = [seat for seat in seats if seat not in skip]
        if squad and missing:
            await self._fill(squad, missing, lost)

    async def _settle(self, made: Worktree) -> None:
        """Remove a worktree nobody works in now, unless that would lose work."""
        reason = await asyncio.to_thread(self._git.keep_reason, made)
        if reason is None:
            try:
                await asyncio.to_thread(self._git.remove, made)
            except SquadError as error:
                reason = str(error)
        await self._store.drop(made)
        if reason is not None:
            await self._tell(
                made.leader,
                f"{short_name(made.thread_key)} no longer uses its worktree, which "
                f"is kept: {made.path} on branch {made.branch}. Why: {reason}",
            )

    async def _fill(
        self, squad: Squad, seats: list[_Seat], lost: dict[_Seat, Worktree]
    ) -> None:
        """Make worktrees, those in ``lost`` as they were, and tell the leader."""
        done: list[str] = []
        news: list[str] = []
        async with self._naming[_slug(squad.name)]:
            for number, seat in enumerate(seats):
                try:
                    if seat in lost:
                        await asyncio.to_thread(self._git.remake, lost[seat])
                    else:
                        made = await asyncio.to_thread(self._make, squad, seat)
                        await self._store.add(made)
                except SquadError as error:
                    # The others would wait as long for the same repo.
                    hung = isinstance(error, GitTimeoutError)
                    failed = seats[number:] if hung else [seat]
                    self._failed[squad.key].update(failed)
                    names = short_names([seat.thread_key for seat in failed])
                    news.append(f"no worktree for {names}: {error}")
                    if hung:
                        break
                    continue
                done.append(seat.thread_key)
        if news:
            news.append("Once that is fixed, set the squad's repo again to retry.")
        if done:
            news += await self._uncommitted(seats[0].repo, done)
        if news:
            await self._tell(squad.leader, "\n".join(news))

    async def _uncommitted(self, repo: str, made: list[str]) -> list[str]:
        """Say what the new worktrees lack of the repo's own checkout, if anything."""
        try:
            if not await asyncio.to_thread(self._git.dirty, Path(repo)):
                return []
        except SquadError as error:
            return [f"could not check for uncommitted changes: {error}"]
        return [
            f"{repo} has uncommitted changes, which the new worktrees do not have "
            f"({short_names(made)})"
        ]

    def _make(self, squad: Squad, seat: _Seat) -> Worktree:
        repo, key = seat.repo, seat.thread_key
        # An iMessage leader's key is a phone number, and a branch may be pushed.
        name = short_name(key) if key.startswith(WEB_PREFIX) else "leader"
        team, base = _slug(squad.name), _slug(name)
        number, slug = 1, base
        while True:
            folder, branch = self._folder / team / slug, f"squad/{team}/{slug}"
            taken = os.path.lexists(folder)
            if not taken and not self._git.has_branch(Path(repo), branch):
                break
            number += 1
            slug = f"{base}-{number}"
        self._git.add(Path(repo), folder, branch)
        return Worktree(key, squad.key, squad.leader, repo, str(folder), branch)


def _seats(squad: Squad) -> list[_Seat]:
    """Every session that should have a worktree; none without a repo."""
    if squad.repo is None:
        return []
    keys = (squad.leader, *squad.members)
    return [_Seat(squad.key, squad.repo, key) for key in keys]
