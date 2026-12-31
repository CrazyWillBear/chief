"""The owner's own order of the web sidebar's chats and squads, top down."""

from collections.abc import Callable, Sequence

from sqlalchemy import delete, func, insert, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from chief.persistence.chat_schedules import ChatScheduleStore
from chief.persistence.db import SessionFactory
from chief.persistence.models import SessionRow, SidebarPlaceRow


def moved(order: list[str], keys: Sequence[str], before: str | None) -> list[str]:
    """Return an order with some keys moved together to just before another.

    Args:
        order: The order now.
        keys: The keys to move, in the order they are to have.
        before: The key they go before; None, or one not in the order, is the end.
    """
    rest = [key for key in order if key not in keys]
    at = rest.index(before) if before in rest else len(rest)
    return [*rest[:at], *keys, *rest[at:]]


def merged(stored: list[str], shown: Sequence[str]) -> list[str]:
    """Add the keys a page shows to an order that lacks them, where it shows them.

    Args:
        stored: The saved order, which keeps its own.
        shown: Every key as the page orders them.
    """
    have, below = set(stored), None
    # The keys to add, by the stored key each run of them shows above; bottom up.
    above: dict[str | None, list[str]] = {}
    for key in reversed(shown):
        if key in have:
            below = key
        else:
            above.setdefault(below, []).append(key)
    order: list[str] = []
    for key in stored:
        order += [*reversed(above.get(key, [])), key]
    return [*order, *reversed(above.get(None, []))]


async def save_beside(db: AsyncSession, key: str, leader: str) -> None:
    """Save a new squad's key just above its leader's, without committing.

    So the squad keeps that place when its leader changes. A leader with no place
    goes on top with it; while nothing is arranged, neither is saved.

    Args:
        db: The session that makes the squad.
        key: The squad's ``Squad.key``.
        leader: The leading thread's key.
    """
    place = SidebarPlaceRow.place
    keys = [key]
    at = await db.scalar(select(place).where(SidebarPlaceRow.key == leader))
    if at is None:
        keys.append(leader)
        at = await db.scalar(select(func.min(place)))
    if at is None:
        return
    moved_down = update(SidebarPlaceRow).where(place >= at)
    await db.execute(moved_down.values(place=place + len(keys)))
    db.add_all(SidebarPlaceRow(key=k, place=at + n) for n, k in enumerate(keys))


async def forget_place(db: AsyncSession, key: str) -> None:
    """Drop a key's place, without committing, so its name starts afresh.

    Args:
        db: The session that deletes the chat.
        key: The chat's thread key.
    """
    await db.execute(delete(SidebarPlaceRow).where(SidebarPlaceRow.key == key))


class SidebarStore(ChatScheduleStore):
    """The message store's read for the sidebar."""

    async def channels(self) -> dict[str, str]:
        """Map every thread's key to its channel."""
        async with self._factory() as db:
            rows = await db.execute(select(SessionRow.thread_key, SessionRow.channel))
            return {thread_key: channel for thread_key, channel in rows}


class SidebarOrder:
    """Reads and changes the saved order, one commit per change."""

    def __init__(self, session_factory: SessionFactory) -> None:
        """Bind to a session factory.

        Args:
            session_factory: Opens one database session per operation.
        """
        self._factory = session_factory

    async def read(self) -> list[str]:
        """List the keys in order; empty until something is arranged."""
        async with self._factory() as db:
            rows = select(SidebarPlaceRow.key).order_by(SidebarPlaceRow.place)
            return list(await db.scalars(rows))

    async def move(
        self, keys: Sequence[str], before: str | None, shown: Sequence[str]
    ) -> tuple[list[str], list[str]]:
        """Move keys to just before another, saving what is shown but not yet stored.

        Args:
            keys: The keys that move, together.
            before: The key they go before; None for the end.
            shown: Every key in the page's own order.

        Returns:
            The order before the move and after it.
        """
        return await self._change(lambda was: moved(merged(was, shown), keys, before))

    async def restore(self, was: list[str], now: list[str]) -> bool:
        """Undo a move.

        Args:
            was: The order before it.
            now: The order it left.

        Returns:
            False when the order has changed since, and is left alone.
        """
        found, _ = await self._change(lambda order: was if order == now else order)
        return found == now

    async def _change(
        self, change: Callable[[list[str]], list[str]]
    ) -> tuple[list[str], list[str]]:
        async with self._factory() as db:
            # The delete comes first: it takes the write lock, so no other change
            # can land between this read and the write.
            rows = await db.execute(
                delete(SidebarPlaceRow).returning(
                    SidebarPlaceRow.key, SidebarPlaceRow.place
                )
            )
            was = [key for key, _ in sorted(rows, key=lambda row: row.place)]
            now = change(was)
            if now:
                places = [{"key": key, "place": at} for at, key in enumerate(now)]
                await db.execute(insert(SidebarPlaceRow), places)
            await db.commit()
        return was, now
