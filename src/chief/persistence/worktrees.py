"""Worktree rows: the git worktree each squad session was given."""

from dataclasses import dataclass

from sqlalchemy import delete, select, update

from chief.persistence.db import SessionFactory
from chief.persistence.models import SquadWorktreeRow


@dataclass(frozen=True)
class Worktree:
    """One session's worktree.

    Attributes:
        thread_key: The session it was made for.
        squad_key: The squad it was made in (``Squad.key``).
        leader: The session told what becomes of it.
        repo: The repository's top folder.
        path: The worktree's folder.
        branch: The branch made with it.
    """

    thread_key: str
    squad_key: str
    leader: str
    repo: str
    path: str
    branch: str


def worktree_of(row: SquadWorktreeRow) -> Worktree:
    """Read a row.

    Args:
        row: The stored row.
    """
    return Worktree(
        row.thread_key, row.squad_key, row.leader, row.repo, row.path, row.branch
    )


class WorktreeStore:
    """Reads and writes worktree rows, one commit per operation."""

    def __init__(self, session_factory: SessionFactory) -> None:
        """Bind the store to a session factory.

        Args:
            session_factory: Opens one database session per operation.
        """
        self._factory = session_factory

    async def all(self) -> list[Worktree]:
        """List every worktree not yet settled, oldest first."""
        async with self._factory() as db:
            rows = await db.scalars(
                select(SquadWorktreeRow).order_by(SquadWorktreeRow.created_at)
            )
            return [worktree_of(row) for row in rows]

    async def add(self, worktree: Worktree) -> None:
        """Record a worktree.

        Args:
            worktree: The new worktree; its session must have none in that squad.
        """
        async with self._factory() as db:
            db.add(SquadWorktreeRow(**vars(worktree)))
            await db.commit()

    async def drop(self, worktree: Worktree) -> None:
        """Forget a worktree; the folder is not touched.

        Args:
            worktree: The worktree.
        """
        async with self._factory() as db:
            await db.execute(
                delete(SquadWorktreeRow).where(
                    SquadWorktreeRow.squad_key == worktree.squad_key,
                    SquadWorktreeRow.thread_key == worktree.thread_key,
                )
            )
            await db.commit()

    async def set_leader(self, squad_key: str, leader: str) -> None:
        """Change who is told about a squad's worktrees.

        Args:
            squad_key: The squad (``Squad.key``).
            leader: The session to tell from now on.
        """
        async with self._factory() as db:
            await db.execute(
                update(SquadWorktreeRow)
                .where(SquadWorktreeRow.squad_key == squad_key)
                .values(leader=leader)
            )
            await db.commit()
