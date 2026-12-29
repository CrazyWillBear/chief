"""Open approval cards, kept so a restart can tell their sessions what became of them.

A row is written when its card opens, marked when the card is held, and deleted
when it closes. A row still there at boot is a card the last process never closed.
"""

from collections.abc import Callable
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
        question: The card's text.
        held: Whether it was held for a squad leader.
    """

    id: int
    thread_key: str
    question: str
    held: bool


class OpenCardStore:
    """The approval broker's ledger of open cards, one commit per operation."""

    def __init__(self, session_factory: SessionFactory) -> None:
        """Bind the store to a session factory.

        Args:
            session_factory: Opens one database session per operation.
        """
        self._factory = session_factory

    async def open(
        self, thread_key: str, question: Callable[[int], str]
    ) -> tuple[int, str]:
        """Record a new card and take its number.

        Args:
            thread_key: The thread the call belongs to.
            question: Builds the card's text from its number.

        Returns:
            The card's number and text.
        """
        async with self._factory() as db:
            row = OpenCardRow(thread_key=thread_key, question="", held=False)
            db.add(row)
            await db.flush()
            card_id = row.id
            text = question(card_id)
            row.question = text
            await db.commit()
        return card_id, text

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

    async def close(self, card_id: int) -> None:
        """Forget a card that closed.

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
            return [OpenCard(r.id, r.thread_key, r.question, r.held) for r in rows]
