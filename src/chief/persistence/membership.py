"""Joining and leaving a squad, each a step of the caller's transaction."""

from sqlalchemy import delete, exists, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from chief.persistence.board import drop_orphans, give_up_seat
from chief.persistence.models import SessionRow, SquadMemberRow, SquadRow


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


async def join(
    db: AsyncSession,
    squad_id: int,
    thread_key: str,
    made: bool,
    temporary: bool = False,
) -> None:
    """Put a thread in a squad, within the caller's transaction.

    Args:
        db: The open database session; the caller commits.
        squad_id: The squad.
        thread_key: The joining thread.
        made: Whether its session was created for the squad.
        temporary: Whether it does one job, then finishes.
    """
    db.add(
        SquadMemberRow(
            thread_key=thread_key, squad_id=squad_id, made=made, temporary=temporary
        )
    )
    # A member reaches the owner through its leader, so its own proxy goes.
    await db.execute(
        update(SessionRow).where(SessionRow.thread_key == thread_key).values(proxy=None)
    )
