"""Squad rows: who leads each squad and which sessions are in it.

Storage only: who may lead or join is decided in ``chief.squads.service``.
"""

from collections.abc import Callable
from dataclasses import dataclass, field

from sqlalchemy import delete, exists, literal_column, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from chief.persistence.board import drop_orphans, give_up_seat, take_seat
from chief.persistence.db import SessionFactory
from chief.persistence.models import SquadMemberRow, SquadRow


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
        stopped: Whether ``/squad stop`` holds its members (not its leader).
        limit_usd: Dollars its members may spend before it stops; None for none.
    """

    id: int
    name: str
    leader: str
    leader_made: bool
    key: str
    members: dict[str, bool] = field(default_factory=dict)
    stopped: bool = False
    limit_usd: float | None = None


def _squad(row: SquadRow) -> Squad:
    # SQLite drops the zone, so a row just made must be written without it too.
    created = row.created_at.replace(tzinfo=None).isoformat()
    return Squad(
        row.id,
        row.name,
        row.leader,
        row.leader_made,
        f"{row.id}@{created}",
        stopped=bool(row.stopped),
        limit_usd=row.limit_usd,
    )


async def leave(db: AsyncSession, thread_key: str) -> None:
    """Take a thread out of its squad, within the caller's transaction.

    A squad this leaves with no members is deleted, and so is an empty squad
    the thread leads; its board goes with it.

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
    await give_up_seat(db, thread_key)
    await drop_orphans(db)


class SquadStore:
    """Reads and writes squads, one commit per operation."""

    def __init__(
        self,
        session_factory: SessionFactory,
        changed: Callable[[], None] = lambda: None,
    ) -> None:
        """Bind the store to a session factory.

        Args:
            session_factory: Opens one database session per operation.
            changed: Called after each write has committed.
        """
        self._factory = session_factory
        self._changed = changed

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
        return list(squads.values())

    async def insert(
        self, name: str, leader: str, made: bool, member: tuple[str, bool] | None = None
    ) -> Squad:
        """Create a squad, and optionally put one session in it, in one commit.

        Args:
            name: Its name.
            leader: The leading thread's key.
            made: Whether the leader's session was created for it.
            member: A session to join it, as (thread key, whether it was made
                for the squad).

        Returns:
            The new squad.
        """
        members: dict[str, bool] = {}
        async with self._factory() as db:
            row = SquadRow(name=name, leader=leader, leader_made=made)
            db.add(row)
            await db.flush()  # gives the row its id
            await take_seat(db, row.id, leader)
            if member is not None:
                thread_key, member_made = member
                db.add(
                    SquadMemberRow(
                        thread_key=thread_key, squad_id=row.id, made=member_made
                    )
                )
                await take_seat(db, row.id, thread_key)
                members[thread_key] = member_made
            await db.commit()
            squad = _squad(row)
        self._changed()
        squad.members.update(members)
        return squad

    async def add_member(self, squad_id: int, thread_key: str, made: bool) -> None:
        """Add a thread to a squad.

        Args:
            squad_id: The squad.
            thread_key: The joining thread; it must be in no squad.
            made: Whether its session was created for the squad.
        """
        async with self._factory() as db:
            db.add(SquadMemberRow(thread_key=thread_key, squad_id=squad_id, made=made))
            await take_seat(db, squad_id, thread_key)
            await db.commit()
        self._changed()

    async def remove(self, thread_key: str) -> None:
        """Take a thread out of its squad (see :func:`leave`).

        Args:
            thread_key: The leaving thread.
        """
        async with self._factory() as db:
            await leave(db, thread_key)
            await db.commit()
        self._changed()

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
        self._changed()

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
            was_member = await db.scalar(
                delete(SquadMemberRow)
                .where(SquadMemberRow.thread_key == leader)
                .returning(SquadMemberRow.thread_key)
            )
            if demote:
                db.add(
                    SquadMemberRow(
                        thread_key=squad.leader,
                        squad_id=squad.id,
                        made=squad.leader_made,
                    )
                )
            else:
                await give_up_seat(db, squad.leader)
            if was_member is None:
                await take_seat(db, squad.id, leader)
            await db.execute(
                update(SquadRow)
                .where(SquadRow.id == squad.id)
                .values(leader=leader, leader_made=made)
            )
            await db.commit()
        self._changed()

    async def set_limit(self, squad_id: int, limit: float | None) -> None:
        """Set or clear a squad's spend limit.

        Args:
            squad_id: The squad.
            limit: The limit in dollars; None clears it.
        """
        async with self._factory() as db:
            await db.execute(
                update(SquadRow).where(SquadRow.id == squad_id).values(limit_usd=limit)
            )
            await db.commit()
        self._changed()

    async def set_stopped(self, squad_id: int, stopped: bool) -> bool:
        """Hold a squad's members, or let them run again.

        Args:
            squad_id: The squad.
            stopped: Whether its members are held.

        Returns:
            True only when this call changed the flag, so exactly one of several
            racing calls sees True.
        """
        async with self._factory() as db:
            changed = await db.scalar(
                update(SquadRow)
                .where(
                    SquadRow.id == squad_id,
                    SquadRow.stopped.is_distinct_from(stopped),
                )
                .values(stopped=stopped)
                .returning(SquadRow.id)
            )
            await db.commit()
        if changed is None:
            return False
        self._changed()
        return True

    async def delete(self, squad_id: int) -> None:
        """Delete a squad, its member rows and its board; the sessions stay.

        Args:
            squad_id: The squad.
        """
        async with self._factory() as db:
            await db.execute(
                delete(SquadMemberRow).where(SquadMemberRow.squad_id == squad_id)
            )
            await db.execute(delete(SquadRow).where(SquadRow.id == squad_id))
            await drop_orphans(db)
            await db.commit()
        self._changed()
