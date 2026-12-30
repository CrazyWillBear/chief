"""Open approval cards, kept so a restart can tell their sessions what became of them.

A row is written when its card opens, marked when the card is held, given the
owner's answer before an approved call runs, and deleted once its outcome is in the
transcript. A row still there at boot is a card the last process never finished.
"""

from dataclasses import dataclass

from sqlalchemy import delete, select

from chief.persistence.db import SessionFactory
from chief.persistence.models import OpenCardRow


@dataclass(frozen=True)
class OpenCard:
    """One card left open.

    Attributes:
        id: Its number.
        thread_key: The thread the call belongs to.
        call: The call, by tool name and arguments.
        held: Whether it was held for a squad leader.
        answer: The owner's verdict, or None when no answer was saved.
    """

    id: int
    thread_key: str
    call: str
    held: bool
    answer: str | None = None


class OpenCardStore:
    """The approval broker's ledger of open cards, one commit per operation."""

    def __init__(self, session_factory: SessionFactory) -> None:
        """Bind the store to a session factory.

        Args:
            session_factory: Opens one database session per operation.
        """
        self._factory = session_factory

    async def open(self, thread_key: str, call: str) -> int:
        """Record a new card and take its number.

        Args:
            thread_key: The thread the call belongs to.
            call: The call the card asks about.

        Returns:
            The card's number.
        """
        async with self._factory() as db:
            row = OpenCardRow(thread_key=thread_key, call=call, held=False)
            db.add(row)
            await db.commit()
            return row.id

    async def mark(self, card_id: int, held: bool) -> None:
        """Record whether a card is held; a closed card is left alone.

        Args:
            card_id: The card's number.
            held: Whether the card is held now.
        """
        async with self._factory() as db:
            row = await db.get(OpenCardRow, card_id)
            if row is not None:
                row.held = held
                await db.commit()

    async def answer(self, card_id: int, verdict: str) -> None:
        """Save the owner's verdict on a card before its call runs.

        Args:
            card_id: The card's number.
            verdict: The verdict's value.

        Raises:
            LookupError: When no such card is open.
        """
        async with self._factory() as db:
            row = await db.get(OpenCardRow, card_id)
            if row is None:
                raise LookupError(f"no open card #{card_id}")
            row.answer = verdict
            await db.commit()

    async def close(self, card_id: int) -> None:
        """Forget a card whose outcome is in the transcript.

        Args:
            card_id: The card's number.
        """
        async with self._factory() as db:
            await db.execute(delete(OpenCardRow).where(OpenCardRow.id == card_id))
            await db.commit()

    async def left_open(self) -> list[OpenCard]:
        """List the cards still recorded, oldest first."""
        async with self._factory() as db:
            rows = await db.scalars(select(OpenCardRow).order_by(OpenCardRow.id))
            return [
                OpenCard(r.id, r.thread_key, r.call, r.held, r.answer) for r in rows
            ]
