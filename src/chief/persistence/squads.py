"""Squad rows: who leads each squad and which sessions are in it.

Storage only: who may lead or join is decided in ``chief.squads.service``.
"""

from dataclasses import dataclass, field

from sqlalchemy import delete, exists, literal_column, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from chief.persistence.db import SessionFactory
from chief.persistence.models import SquadMemberRow, SquadRow, SquadWorktreeRow
from chief.persistence.worktrees import Worktree, worktree_of


@dataclass(frozen=True)
class Squad:
    """One squad as stored.

    Attributes:
        id: Its row id; SQLite may give a deleted squad's to the next one.
        name: Its unique name.
        leader: The leading thread's key; never among ``members``.
        leader_made: Whether the leader's session was created for the squad.
        key: Its identity, which no other squad ever gets.
        members: Each member's thread key, in join order, mapped to whether its
            session was created for the squad.
        repo: The git repo the squad works on, if it has one.
        landing: The owner's note on how the squad's work lands.
        worktrees: Each session's worktree. Not compared: making one is no change
            to who is in the squad.
    """

    id: int
    name: str
    leader: str
    leader_made: bool
    key: str
    members: dict[str, bool] = field(default_factory=dict)
    repo: str | None = None
    landing: str | None = None
    worktrees: dict[str, Worktree] = field(default_factory=dict, compare=False)


def _squad(row: SquadRow) -> Squad:
    # SQLite drops the zone, so a row just made must be written without it too.
    created = row.created_at.replace(tzinfo=None).isoformat()
    return Squad(
        row.id,
        row.name,
        row.leader,
        row.leader_made,
        f"{row.id}@{created}",
        repo=row.repo,
        landing=row.landing,
    )


async def leave(db: AsyncSession, thread_key: str) -> None:
    """Take a thread out of its squad, within the caller's transaction.

    A squad this leaves with no members is deleted, and so is an empty squad
    the thread leads.

    Args:
        db: The open database session; the caller commits.
        thread_key: The leaving thread.
    """
    squad_id = await db.scalar(
        select(SquadMemberRow.squad_id).where(SquadMemberRow.thread_key == thread_key)
    )
    await db.execute(
        delete(SquadMemberRow).where(SquadMemberRow.thread_key == thread_key)
    )
    await db.execute(
        delete(SquadRow).where(
            (SquadRow.id == squad_id) | (SquadRow.leader == thread_key),
            ~exists().where(SquadMemberRow.squad_id == SquadRow.id),
        )
    )


class SquadStore:
    """Reads and writes squads, one commit per operation."""

    def __init__(self, session_factory: SessionFactory) -> None:
        """Bind the store to a session factory.

        Args:
            session_factory: Opens one database session per operation.
        """
        self._factory = session_factory

    async def all(self) -> list[Squad]:
        """List every squad with its members, oldest squad first."""
        squads: dict[int, Squad] = {}
        # One query, so a squad deleted meanwhile can't leave a stray member.
        async with self._factory() as db:
            rows = await db.execute(
                select(SquadRow, SquadMemberRow)
                .outerjoin(SquadMemberRow, SquadMemberRow.squad_id == SquadRow.id)
                .order_by(
                    SquadRow.id,
                    SquadMemberRow.created_at,
                    literal_column("squad_members.rowid"),
                )
            )
            for row, member in rows:
                squad = squads.setdefault(row.id, _squad(row))
                if member is not None:
                    squad.members[member.thread_key] = member.made
            keyed = {squad.key: squad for squad in squads.values()}
            for made in await db.scalars(select(SquadWorktreeRow)):
                if (owner := keyed.get(made.squad_key)) is not None:
                    owner.worktrees[made.thread_key] = worktree_of(made)
        return list(squads.values())

    async def insert(self, name: str, leader: str, made: bool) -> Squad:
        """Create a squad with no members.

        Args:
            name: Its name.
            leader: The leading thread's key.
            made: Whether the leader's session was created for it.

        Returns:
            The new squad.
        """
        async with self._factory() as db:
            row = SquadRow(name=name, leader=leader, leader_made=made)
            db.add(row)
            await db.commit()
            return _squad(row)

    async def add_member(self, squad_id: int, thread_key: str, made: bool) -> None:
        """Add a thread to a squad.

        Args:
            squad_id: The squad.
            thread_key: The joining thread; it must be in no squad.
            made: Whether its session was created for the squad.
        """
        async with self._factory() as db:
            db.add(SquadMemberRow(thread_key=thread_key, squad_id=squad_id, made=made))
            await db.commit()

    async def remove(self, thread_key: str) -> None:
        """Take a thread out of its squad (see :func:`leave`).

        Args:
            thread_key: The leaving thread.
        """
        async with self._factory() as db:
            await leave(db, thread_key)
            await db.commit()

    async def rename(self, squad_id: int, name: str) -> None:
        """Rename a squad.

        Args:
            squad_id: The squad.
            name: Its new name.
        """
        async with self._factory() as db:
            await db.execute(
                update(SquadRow).where(SquadRow.id == squad_id).values(name=name)
            )
            await db.commit()

    async def set_repo(
        self, squad_id: int, repo: str | None, landing: str | None
    ) -> None:
        """Set the repo a squad works on and how its work lands.

        Args:
            squad_id: The squad.
            repo: The repository's top folder.
            landing: The note on how work lands.
        """
        async with self._factory() as db:
            await db.execute(
                update(SquadRow)
                .where(SquadRow.id == squad_id)
                .values(repo=repo, landing=landing)
            )
            await db.commit()

    async def set_leader(
        self, squad: Squad, leader: str, made: bool, demote: bool
    ) -> None:
        """Replace a squad's leader in one commit.

        Args:
            squad: The squad as it is now.
            leader: The new leader; it stops being a member if it was one.
            made: Whether its session was created for the squad.
            demote: Whether the old leader stays, as a member.
        """
        async with self._factory() as db:
            await db.execute(
                delete(SquadMemberRow).where(SquadMemberRow.thread_key == leader)
            )
            if demote:
                db.add(
                    SquadMemberRow(
                        thread_key=squad.leader,
                        squad_id=squad.id,
                        made=squad.leader_made,
                    )
                )
            await db.execute(
                update(SquadRow)
                .where(SquadRow.id == squad.id)
                .values(leader=leader, leader_made=made)
            )
            await db.commit()

    async def delete(self, squad_id: int) -> None:
        """Delete a squad and its member rows; the sessions stay.

        Args:
            squad_id: The squad.
        """
        async with self._factory() as db:
            await db.execute(
                delete(SquadMemberRow).where(SquadMemberRow.squad_id == squad_id)
            )
            await db.execute(delete(SquadRow).where(SquadRow.id == squad_id))
            await db.commit()
