"""Squad rows: who leads each squad, who is in it, and who speaks for whom.

Storage only: who may lead, join or be a proxy is decided in ``chief.squads.service``.
"""

from collections.abc import Callable, Sequence
from dataclasses import dataclass, field

from sqlalchemy import delete, literal_column, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from chief.persistence.board import drop_orphans, give_up_seat, posts_among, take_seat
from chief.persistence.db import SessionFactory
from chief.persistence.finished import FinishedStore
from chief.persistence.mail import drop_between
from chief.persistence.membership import join, leave
from chief.persistence.models import (
    DirectRow,
    SquadMemberRow,
    SquadRow,
    SquadWorktreeRow,
)
from chief.persistence.sidebar import moved, save_beside
from chief.persistence.squad_settings import SquadSettings
from chief.persistence.tasks import TaskStore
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
        members: Each member's thread key, mapped to whether its session was created
            for the squad: the ones the owner placed in that order, then the rest in
            join order.
        stopped: Whether ``/squad stop`` holds its members (not its leader).
        repo: The git repo the squad works on, if it has one.
        landing: The owner's note on how the squad's work lands.
        worktrees: Each session's worktree. Not compared: making one is no change
            to who is in the squad.
        limit_usd: Dollars its members may spend before it stops; None for none.
        temporary: The members that do one job, then finish.
        origin: The chat or leader whose auto-mode setting the squad was made with.
        members_talk: Whether its members may talk to each other; see
            :attr:`members_isolated`.
        permission_groups: The permission group names a new member starts with;
            empty for none.
    """

    id: int
    name: str
    leader: str
    leader_made: bool
    key: str
    members: dict[str, bool] = field(default_factory=dict)
    stopped: bool = False
    repo: str | None = None
    landing: str | None = None
    worktrees: dict[str, Worktree] = field(default_factory=dict, compare=False)
    limit_usd: float | None = None
    temporary: set[str] = field(default_factory=set)
    origin: str | None = None
    members_talk: bool = True
    permission_groups: tuple[str, ...] = ()

    @property
    def members_isolated(self) -> bool:
        """Whether its members may not talk to each other or read the group chat.

        The leader is not cut off: it still talks to each member.
        """
        return not self.members_talk

    @property
    def outside_key(self) -> str:
        """The key its chats with others are charged under, apart from its limit.

        It is stored as the squad's spend, so the spend total and the limit never
        count it, and it matches no squad.
        """
        return f"{self.key} outside"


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
        repo=row.repo,
        landing=row.landing,
        limit_usd=row.limit_usd,
        origin=row.origin,
        members_talk=row.members_talk is not False,
        permission_groups=tuple(row.permission_groups or ()),
    )


async def _close_off(db: AsyncSession, squad_id: int, thread_key: str) -> None:
    """Drop what a session becoming a member of a closed squad may not get."""
    talk = select(SquadRow.members_talk).where(SquadRow.id == squad_id)
    if await db.scalar(talk) is False:
        await drop_between(db, squad_id, to=thread_key)


class SquadStore(SquadSettings):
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
        super().__init__(session_factory, changed)
        self.tasks = TaskStore(session_factory, changed)
        self.finished = FinishedStore(session_factory, changed)
        # As of the last ``all()``: a turn's tool list can't wait for a query.
        self.temporary: frozenset[str] = frozenset()
        # Likewise: every squad's sessions, for the page's updates as well.
        self.inside: frozenset[str] = frozenset()
        # And, where members talk is off, those squads' members, then with leaders.
        self.cut_off: frozenset[str] = frozenset()
        self.isolated: frozenset[str] = frozenset()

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
                    SquadMemberRow.place.is_(None),
                    SquadMemberRow.place,
                    SquadMemberRow.created_at,
                    literal_column("squad_members.rowid"),
                )
            )
            for row, member in rows:
                squad = squads.setdefault(row.id, _squad(row))
                if member is not None:
                    squad.members[member.thread_key] = member.made
                    if member.temporary:
                        squad.temporary.add(member.thread_key)
            keyed = {squad.key: squad for squad in squads.values()}
            for made in await db.scalars(select(SquadWorktreeRow)):
                if (owner := keyed.get(made.squad_key)) is not None:
                    owner.worktrees[made.thread_key] = worktree_of(made)
        self.temporary = frozenset().union(*(s.temporary for s in squads.values()))
        self.inside = frozenset(
            thread for s in squads.values() for thread in (s.leader, *s.members)
        )
        closed = [s for s in squads.values() if s.members_isolated]
        self.cut_off = frozenset(thread for s in closed for thread in s.members)
        self.isolated = self.cut_off.union(s.leader for s in closed)
        return list(squads.values())

    async def posts_among(self, thread_key: str, ids: Sequence[str]) -> dict[str, bool]:
        """Tell which of some mail ids are posts, and whether each woke a thread.

        Args:
            thread_key: The reading thread.
            ids: The ids of mail and posts it reads.
        """
        async with self._factory() as db:
            return await posts_among(db, thread_key, ids)

    async def insert(
        self,
        name: str,
        leader: str,
        made: bool,
        member: tuple[str, bool] | None = None,
        origin: str | None = None,
    ) -> Squad:
        """Create a squad, and optionally put one session in it, in one commit.

        Args:
            name: Its name.
            leader: The leading thread's key.
            made: Whether the leader's session was created for it.
            member: A session to join it, as (thread key, whether it was made
                for the squad).
            origin: The chat or leader whose auto-mode setting it is made with.

        Returns:
            The new squad.
        """
        members: dict[str, bool] = {}
        async with self._factory() as db:
            row = SquadRow(name=name, leader=leader, leader_made=made, origin=origin)
            db.add(row)
            await db.flush()  # gives the row its id
            await take_seat(db, row.id, leader)
            if member is not None:
                thread_key, member_made = member
                await join(db, row.id, thread_key, member_made)
                await take_seat(db, row.id, thread_key)
                members[thread_key] = member_made
            squad = _squad(row)
            await save_beside(db, squad.key, leader)
            await db.commit()
        self._changed()
        squad.members.update(members)
        return squad

    async def add_member(
        self, squad_id: int, thread_key: str, made: bool, temporary: bool = False
    ) -> None:
        """Add a thread to a squad.

        Args:
            squad_id: The squad.
            thread_key: The joining thread; it must be in no squad.
            made: Whether its session was created for the squad.
            temporary: Whether it does one job, then finishes.
        """
        async with self._factory() as db:
            await join(db, squad_id, thread_key, made, temporary)
            await take_seat(db, squad_id, thread_key)
            await _close_off(db, squad_id, thread_key)
            await db.commit()
        self._changed()

    async def place_member(
        self, squad: Squad, thread_key: str, before: str | None
    ) -> None:
        """Put a member just before another in its squad's order.

        Args:
            squad: The squad as it is now.
            thread_key: The member to place.
            before: The member it goes before; None, or one that left, is last.
        """
        order = moved(list(squad.members), [thread_key], before)
        async with self._factory() as db:
            for place, key in enumerate(order):
                await db.execute(
                    update(SquadMemberRow)
                    .where(SquadMemberRow.thread_key == key)
                    .values(place=place)
                )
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
                await join(db, squad.id, squad.leader, squad.leader_made)
                await _close_off(db, squad.id, squad.leader)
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

    async def delete(self, squad_id: int) -> None:
        """Delete a squad, its member rows and its board; the sessions stay.

        Args:
            squad_id: The squad.
        """
        async with self._factory() as db:
            await db.execute(
                delete(SquadMemberRow).where(SquadMemberRow.squad_id == squad_id)
            )
            row = await db.get(SquadRow, squad_id)
            if row is not None:
                await db.execute(
                    delete(DirectRow).where(DirectRow.squad_key == _squad(row).key)
                )
            await db.execute(delete(SquadRow).where(SquadRow.id == squad_id))
            await drop_orphans(db)
            await db.commit()
        self._changed()
