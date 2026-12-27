"""Finished sessions: temporary squad members whose job is done.

A row makes its session read only from the moment it is saved. It outlives the
squad, and goes with the session (``MessageStore.delete_session``).
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING

from sqlalchemy import select

from chief.persistence.db import SessionFactory
from chief.persistence.membership import leave
from chief.persistence.models import FinishedSessionRow, PeerMessageRow
from chief.persistence.tasks import SquadTask, save_tasks

if TYPE_CHECKING:
    from chief.persistence.squads import Squad


@dataclass(frozen=True)
class Finished:
    """One finished session.

    Attributes:
        thread_key: Its thread key.
        squad_key: The key of the squad it was in, which may be gone.
        squad: That squad's name when it finished.
        leader: Who led that squad then.
        at: When it finished, in epoch seconds.
    """

    thread_key: str
    squad_key: str
    squad: str
    leader: str
    at: float


def _finished(row: FinishedSessionRow) -> Finished:
    return Finished(
        row.thread_key, row.squad_key, row.squad_name, row.leader, row.finished_at
    )


class FinishedStore:
    """Reads and writes finished sessions, one commit per operation."""

    def __init__(
        self, session_factory: SessionFactory, changed: Callable[[], None]
    ) -> None:
        """Bind the store to a session factory.

        Args:
            session_factory: Opens one database session per operation.
            changed: Called after each write has committed.
        """
        self._factory = session_factory
        self._changed = changed

    async def all(self) -> list[Finished]:
        """List every finished session, newest first."""
        async with self._factory() as db:
            rows = await db.scalars(
                select(FinishedSessionRow).order_by(
                    FinishedSessionRow.finished_at.desc()
                )
            )
            return [_finished(row) for row in rows]

    async def get(self, thread_key: str) -> Finished | None:
        """Look up one session; None when it has not finished.

        Args:
            thread_key: The session.
        """
        async with self._factory() as db:
            row = await db.get(FinishedSessionRow, thread_key)
            return _finished(row) if row else None

    async def finish(
        self,
        squad: Squad,
        thread_key: str,
        at: float,
        tasks: Sequence[SquadTask],
        mail: Sequence[PeerMessageRow],
    ) -> None:
        """Mark a member finished and take it out of its squad, in one commit.

        Args:
            squad: The squad it is in.
            thread_key: The member.
            at: The time now, in epoch seconds.
            tasks: The squad's tasks as its finish leaves them.
            mail: Its result to the leader, and what its tasks' ends cause.
        """
        async with self._factory() as db:
            db.add(
                FinishedSessionRow(
                    thread_key=thread_key,
                    squad_key=squad.key,
                    squad_name=squad.name,
                    leader=squad.leader,
                    finished_at=at,
                )
            )
            await save_tasks(db, squad.id, tasks, mail)
            await leave(db, thread_key)
            await db.commit()
        self._changed()
