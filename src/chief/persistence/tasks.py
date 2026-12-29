"""Squad task rows: a squad's board, saved with the mail its changes cause.

The rules that decide what a change does live in ``chief.squads.task_rules``;
this module only stores the board as the rules leave it.
"""

from collections.abc import Callable, Sequence
from dataclasses import asdict, dataclass

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from chief.persistence.db import SessionFactory
from chief.persistence.models import PeerMessageRow, SquadTaskRow

_CLOSED = ("done", "cancelled")


@dataclass(frozen=True)
class TaskNote:
    """One note on a task.

    Attributes:
        author: The thread key of the session that wrote it, or None for the owner.
        at: When it was written, in epoch seconds.
        text: What it says, as written.
    """

    author: str | None
    at: float
    text: str


@dataclass(frozen=True)
class SquadTask:
    """One task as stored.

    Attributes:
        number: Its number within the squad, from 1.
        name: A short title.
        description: What the task is, for whoever is assigned to it.
        status: ``waiting``, ``todo``, ``in_progress``, ``done`` or ``cancelled``.
        result: What the task ended with, written when it is finished.
        depends_on: The numbers of the tasks that must be done first.
        assignees: The thread keys of the sessions it is assigned to.
        reminded: Whether the owner or leader was reminded it is stalled.
        branches: The branches its assignees worked on, recorded as it became
            done, so they still name the work once the assignees have left.
        notes: What was noted on it, oldest first; finishing it adds the result.
    """

    number: int
    name: str
    description: str = ""
    status: str = "todo"
    result: str = ""
    depends_on: tuple[int, ...] = ()
    assignees: tuple[str, ...] = ()
    reminded: bool = False
    branches: tuple[str, ...] = ()
    notes: tuple[TaskNote, ...] = ()

    @property
    def open(self) -> bool:
        """Whether the task is still to be done: not done or cancelled."""
        return self.status not in _CLOSED


def _task(row: SquadTaskRow) -> SquadTask:
    return SquadTask(
        number=row.number,
        name=row.name,
        description=row.description,
        status=row.status,
        result=row.result,
        depends_on=tuple(row.depends_on),
        assignees=tuple(row.assignees),
        reminded=row.reminded,
        branches=tuple(row.branches or []),
        notes=tuple(TaskNote(**note) for note in row.notes or []),
    )


def _row(squad_id: int, task: SquadTask) -> SquadTaskRow:
    return SquadTaskRow(
        squad_id=squad_id,
        number=task.number,
        name=task.name,
        description=task.description,
        status=task.status,
        result=task.result,
        depends_on=list(task.depends_on),
        assignees=list(task.assignees),
        reminded=task.reminded,
        branches=list(task.branches),
        notes=[asdict(note) for note in task.notes],
    )


async def save_tasks(
    db: AsyncSession,
    squad_id: int,
    tasks: Sequence[SquadTask],
    mail: Sequence[PeerMessageRow] = (),
) -> None:
    """Store tasks and their mail, within the caller's transaction.

    Args:
        db: The open database session; the caller commits.
        squad_id: The squad the tasks belong to.
        tasks: Each task to store; a task with the same number is replaced.
        mail: Mail to save with them.
    """
    for task in tasks:
        await db.merge(_row(squad_id, task))
    db.add_all(mail)


class TaskStore:
    """Reads and writes a squad's task board, one commit per save."""

    def __init__(
        self,
        session_factory: SessionFactory,
        changed: Callable[[], None] = lambda: None,
    ) -> None:
        """Bind the store to a session factory.

        Args:
            session_factory: Opens one database session per operation.
            changed: Called after each save has committed.
        """
        self._factory = session_factory
        self._changed = changed

    async def all(self, squad_id: int) -> list[SquadTask]:
        """List a squad's tasks by number.

        Args:
            squad_id: The squad.
        """
        async with self._factory() as db:
            rows = await db.scalars(
                select(SquadTaskRow)
                .where(SquadTaskRow.squad_id == squad_id)
                .order_by(SquadTaskRow.number)
            )
            return [_task(row) for row in rows]

    async def save(
        self,
        squad_id: int,
        tasks: Sequence[SquadTask],
        mail: Sequence[PeerMessageRow] = (),
    ) -> None:
        """Store tasks and the mail their change causes in one commit.

        Args:
            squad_id: The squad the tasks belong to.
            tasks: Each task to store; a task with the same number is replaced.
            mail: Mail to save with them; if any of it can't be saved, none is.
        """
        async with self._factory() as db:
            await save_tasks(db, squad_id, tasks, mail)
            await db.commit()
        self._changed()
