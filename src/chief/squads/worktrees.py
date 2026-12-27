"""Which git worktrees a squad's sessions have, kept in step with who is in it.

:meth:`Worktrees.sync` runs after every squad change and compares the rows with
the squads, so joining, leaving, a new repo and a deleted session or squad all
take the one path.
"""

import asyncio
import os
import re
from collections.abc import Awaitable, Callable, Sequence
from pathlib import Path

from chief.persistence.squads import Squad, SquadStore
from chief.persistence.worktrees import Worktree, WorktreeStore
from chief.squads.repo_git import RepoGit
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
        self._lock = asyncio.Lock()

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

    async def sync(self) -> None:
        """Settle worktrees whose session left, and make the missing ones.

        One that fails is reported to the leader and holds up no other.
        """
        async with self._lock:
            squads = {squad.key: squad for squad in await self._squads.all()}
            for squad in squads.values():
                await self._store.set_leader(squad.key, squad.leader)
            for made in await self._store.all():
                if not _in_use(made, squads.get(made.squad_key)):
                    await self._settle(made)
            for squad in await self._squads.all():
                if squad.repo is not None:
                    await self._fill(squad, squad.repo)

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

    async def _fill(self, squad: Squad, repo: str) -> None:
        """Make a worktree for each of a squad's sessions that has none."""
        new = [k for k in (squad.leader, *squad.members) if k not in squad.worktrees]
        done: list[str] = []
        news: list[str] = []
        for key in new:
            try:
                made = await asyncio.to_thread(self._make, squad, repo, key)
            except SquadError as error:
                news.append(f"{short_name(key)} has no worktree: {error}")
                continue
            await self._store.add(made)
            done.append(key)
        if done:
            try:
                if await asyncio.to_thread(self._git.dirty, Path(repo)):
                    news.append(
                        f"{repo} has uncommitted changes, which the new worktrees "
                        f"do not have ({short_names(done)})"
                    )
            except SquadError as error:
                news.append(f"could not check for uncommitted changes: {error}")
        if news:
            await self._tell(squad.leader, "\n".join(news))

    def _make(self, squad: Squad, repo: str, key: str) -> Worktree:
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


def _in_use(made: Worktree, squad: Squad | None) -> bool:
    return (
        squad is not None
        and made.repo == squad.repo
        and made.thread_key in (squad.leader, *squad.members)
    )
