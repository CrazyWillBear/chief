"""Which git worktrees a squad's sessions have, kept in step with who is in it.

:meth:`Worktrees.sync` runs after every squad change and compares the rows with
the squads, so joining, leaving, a new repo and a deleted session or squad all
take the one path.
"""

import asyncio
import os
import re
from collections import defaultdict
from collections.abc import Awaitable, Callable, Sequence
from pathlib import Path
from typing import NamedTuple

from chief.persistence.squads import Squad, SquadStore
from chief.persistence.worktrees import Worktree, WorktreeStore
from chief.squads.repo_git import GitTimeoutError, RepoGit
from chief.squads.text import WEB_PREFIX, SquadError, short_name, short_names
from chief.tools.files import is_within
from chief.tools.nofollow import real_path

#: Under the instance, and never in its history (``instance_repo.IGNORED``).
WORKTREES_DIR = "worktrees"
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
        self._folder = real_path(root) / WORKTREES_DIR
        self._forbidden = tuple(forbidden)
        self._tell = tell
        #: Sessions some running :meth:`sync` is making or settling a worktree for.
        self._busy: set[str] = set()
        #: Not tried again until the repo is set again or the session rejoins.
        self._failed: set[_Seat] = set()
        #: By folder name, so two sessions never pick the same free name.
        self._naming: defaultdict[str, asyncio.Lock] = defaultdict(asyncio.Lock)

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
        self._failed = {seat for seat in self._failed if seat.squad_key != squad_key}

    async def sync(self) -> None:
        """Settle worktrees whose session left, and make the missing ones.

        Git may take minutes on one repo, so a session another call is busy with is
        left to that call, which looks again before it ends. A failure is told to
        the leader once and holds up no other session.
        """
        while True:
            left, missing = await self._pending()
            # No await until these are marked, so no two calls take one session.
            if not left and not missing:
                return
            claimed = {made.thread_key for group in left.values() for made in group}
            claimed.update(seat.thread_key for _, seats in missing for seat in seats)
            self._busy |= claimed
            try:
                results = await asyncio.gather(
                    *(self._settle_all(group) for group in left.values()),
                    *(self._fill(squad, seats) for squad, seats in missing),
                    return_exceptions=True,
                )
            finally:
                self._busy -= claimed
            for result in results:
                if isinstance(result, BaseException):
                    raise result

    async def _pending(
        self,
    ) -> tuple[dict[str, list[Worktree]], list[tuple[Squad, list[_Seat]]]]:
        """Find the work no call is doing: worktrees to settle and to make."""
        squads = {squad.key: squad for squad in await self._squads.all()}
        for squad in squads.values():
            await self._store.set_leader(squad.key, squad.leader)
        rows = await self._store.all()
        # Nothing below awaits: what is busy must still be so on return.
        left: defaultdict[str, list[Worktree]] = defaultdict(list)
        for made in rows:
            in_use = _in_use(made, squads.get(made.squad_key))
            if not in_use and made.thread_key not in self._busy:
                left[made.squad_key].append(made)
        self._failed &= {seat for squad in squads.values() for seat in _seats(squad)}
        # One whose old worktree is not settled yet gets its new one after that.
        skip = self._busy | {made.thread_key for made in rows}
        missing = []
        for squad in squads.values():
            seats = [
                seat
                for seat in _seats(squad)
                if seat.thread_key not in skip and seat not in self._failed
            ]
            if seats:
                missing.append((squad, seats))
        return left, missing

    async def _settle_all(self, left: list[Worktree]) -> None:
        for made in left:
            if made in await self._store.all():  # not settled since it was read
                await self._settle(made)

    async def _settle(self, made: Worktree) -> None:
        """Remove a worktree nobody works in now, unless that would lose work."""
        reason = await asyncio.to_thread(self._git.keep_reason, made)
        if reason is None:
            try:
                await asyncio.to_thread(self._git.remove, made)
            except SquadError as error:
                reason = str(error)
        await self._store.drop(made.thread_key)
        if reason is not None:
            await self._tell(
                made.leader,
                f"{short_name(made.thread_key)} no longer uses its worktree, which "
                f"is kept: {made.path} on branch {made.branch}. Why: {reason}",
            )

    async def _fill(self, squad: Squad, seats: list[_Seat]) -> None:
        """Make the worktrees of a squad's sessions and tell its leader the news."""
        done: list[str] = []
        news: list[str] = []
        async with self._naming[_slug(squad.name)]:
            for number, seat in enumerate(seats):
                if not await self._lacks(seat):
                    continue
                try:
                    made = await asyncio.to_thread(self._make, squad, seat)
                except SquadError as error:
                    # The others would wait as long for the same repo.
                    hung = isinstance(error, GitTimeoutError)
                    failed = seats[number:] if hung else [seat]
                    self._failed.update(failed)
                    names = short_names([seat.thread_key for seat in failed])
                    news.append(f"no worktree for {names}: {error}")
                    if hung:
                        break
                    continue
                await self._store.add(made)
                done.append(seat.thread_key)
        if news:
            news.append("Once that is fixed, set the squad's repo again to retry.")
        if done:
            news += await self._uncommitted(seats[0].repo, done)
        if news:
            await self._tell(squad.leader, "\n".join(news))

    async def _lacks(self, seat: _Seat) -> bool:
        """Whether a session still needs its worktree, after a wait."""
        wanted = [s for squad in await self._squads.all() for s in _seats(squad)]
        rows = await self._store.all()
        return seat in wanted and all(r.thread_key != seat.thread_key for r in rows)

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


def _in_use(made: Worktree, squad: Squad | None) -> bool:
    return (
        squad is not None
        and made.repo == squad.repo
        and made.thread_key in (squad.leader, *squad.members)
    )
