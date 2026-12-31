"""Budget: OpenRouter dollars per calendar-month cycle, persisted spend.

Exhaustion downgrades the model when a ``downgrade`` role is configured,
otherwise turns are refused until the next cycle.
"""

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from enum import Enum

from sqlalchemy import func, select

from chief.persistence.db import SessionFactory
from chief.persistence.models import SpendRow


class BudgetState(Enum):
    """Where spend stands against the cap."""

    OK = "ok"
    WARN = "warn"
    EXHAUSTED = "exhausted"


@dataclass(frozen=True)
class BudgetStatus:
    """A snapshot of this cycle's spend against the cap."""

    state: BudgetState
    spent: float
    cap: float


@dataclass(frozen=True)
class SquadSpend:
    """What a squad's calls have cost, over all time.

    Attributes:
        spent: Dollars its calls reported.
        uncosted: Whether some of its calls reported no cost, so are not counted.
    """

    spent: float
    uncosted: bool


async def _nothing(squad: str) -> None:
    """Do nothing with a squad's new spend (the default)."""


def _cycle_start() -> datetime:
    now = datetime.now(UTC)
    return now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)


class Budget:
    """Reads and records spend; a cap of 0 means unlimited."""

    def __init__(
        self, factory: SessionFactory, cap_usd: float, warn_ratio: float = 0.8
    ) -> None:
        """Create a budget over persisted spend.

        Args:
            factory: Opens database sessions for the spend table.
            cap_usd: Monthly cap in dollars; 0 means unlimited.
            warn_ratio: Fraction of the cap at which the state turns WARN.
        """
        self._factory = factory
        self.set_limits(cap_usd, warn_ratio)
        self._on_squad_spend: Callable[[str], Awaitable[None]] = _nothing

    def set_limits(self, cap_usd: float, warn_ratio: float) -> None:
        """Change the cap and the warning point; the spend so far counts against them.

        Args:
            cap_usd: Monthly cap in dollars; 0 means unlimited.
            warn_ratio: Fraction of the cap at which the state turns WARN.
        """
        self._cap = cap_usd
        self._warn_ratio = warn_ratio

    def set_on_squad_spend(self, callback: Callable[[str], Awaitable[None]]) -> None:
        """Run ``callback`` after each costed charge to a squad is committed.

        Args:
            callback: Given the squad's key.
        """
        self._on_squad_spend = callback

    async def status(self) -> BudgetStatus:
        """Report where this cycle's spend stands against the cap.

        Returns:
            The state with the spend so far and the cap.
        """
        spent = await self._spent_since(_cycle_start())
        if self._cap <= 0:
            return BudgetStatus(BudgetState.OK, spent, self._cap)
        if spent >= self._cap:
            return BudgetStatus(BudgetState.EXHAUSTED, spent, self._cap)
        if spent >= self._cap * self._warn_ratio:
            return BudgetStatus(BudgetState.WARN, spent, self._cap)
        return BudgetStatus(BudgetState.OK, spent, self._cap)

    async def record(
        self, thread_key: str, cost: float, squad: str | None = None
    ) -> None:
        """Persist one model call's dollar cost.

        A non-positive cost is dropped, unless a squad is charged: its zero row
        marks the squad's spend as uncosted.

        Args:
            thread_key: Thread the call ran on.
            cost: Dollars the call cost.
            squad: The squad's key the cost is charged to, if any.
        """
        if cost <= 0 and squad is None:
            return
        async with self._factory() as db:
            db.add(SpendRow(thread_key=thread_key, cost=max(cost, 0.0), squad=squad))
            await db.commit()
        if squad is not None and cost > 0:
            await self._on_squad_spend(squad)

    async def squad_spend(self, squad: str) -> SquadSpend:
        """Total what a squad's calls have cost, over all time.

        Args:
            squad: The squad's key.

        Returns:
            The dollars spent, and whether some call reported no cost.
        """
        async with self._factory() as db:
            total, least = (
                await db.execute(
                    select(func.sum(SpendRow.cost), func.min(SpendRow.cost)).where(
                        SpendRow.squad == squad
                    )
                )
            ).one()
        return SquadSpend(float(total or 0.0), uncosted=least == 0)

    async def _spent_since(self, start: datetime) -> float:
        async with self._factory() as db:
            total = await db.scalar(
                select(func.sum(SpendRow.cost)).where(SpendRow.created_at >= start)
            )
            return float(total or 0.0)
