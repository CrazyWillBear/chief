"""Group chat rows: the posts, whom each one wakes, and how far each reader is.

A post is stored once. Its readers get it through their mail
(``chief.persistence.mail``), which reads and marks it with the helpers here.
"""

import time
from collections.abc import Callable, Mapping, Sequence

from sqlalchemy import ScalarSelect, Select, delete, func, select, update
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import InstrumentedAttribute

from chief.persistence.db import SessionFactory
from chief.persistence.models import (
    PeerMessageRow,
    SquadPostRow,
    SquadReaderRow,
    SquadRow,
    SquadTaskRow,
    SquadWakeRow,
)

# How many earlier posts a session that just joined still gets to read.
RECENT_POSTS = 10


async def take_seat(db: AsyncSession, squad_id: int, thread_key: str) -> None:
    """Start a joining thread a few posts back; the caller commits.

    With members talk off it starts at the end: there is nothing to catch up on.

    Args:
        db: The open database session.
        squad_id: The squad it joins.
        thread_key: The joining thread.
    """
    talk = await db.scalar(select(SquadRow.members_talk).where(SquadRow.id == squad_id))
    last_skipped = await db.scalar(
        select(SquadPostRow.id)
        .where(SquadPostRow.squad_id == squad_id)
        .order_by(SquadPostRow.id.desc())
        .offset(0 if talk is False else RECENT_POSTS)
        .limit(1)
    )
    db.add(
        SquadReaderRow(thread_key=thread_key, squad_id=squad_id, read=last_skipped or 0)
    )


def newest_post(squad_id: int | InstrumentedAttribute[int]) -> ScalarSelect[int]:
    """Select the id of a board's newest post, 0 when it has none.

    Args:
        squad_id: The squad, or the column of an outer query that names it.
    """
    return (
        select(func.coalesce(func.max(SquadPostRow.id), 0))
        .where(SquadPostRow.squad_id == squad_id)
        .scalar_subquery()
    )


async def skip_unread(db: AsyncSession, squad_id: int) -> None:
    """Pass every reader of a board over what it has not read; the caller commits.

    The wakes it was owed go with it, so no skipped post reads as delivered.

    Args:
        db: The open database session.
        squad_id: The squad whose board it is.
    """
    posts = select(SquadPostRow.id).where(SquadPostRow.squad_id == squad_id)
    await db.execute(
        delete(SquadWakeRow)
        .where(SquadWakeRow.post_id.in_(posts), SquadWakeRow.read_at.is_(None))
        .execution_options(synchronize_session=False)
    )
    await db.execute(
        update(SquadReaderRow)
        .where(SquadReaderRow.squad_id == squad_id)
        .values(read=newest_post(squad_id))
        .execution_options(synchronize_session=False)
    )


async def give_up_seat(db: AsyncSession, thread_key: str) -> None:
    """Forget what a leaving thread read and was owed; the caller commits.

    Args:
        db: The open database session.
        thread_key: The leaving thread.
    """
    for row in (SquadReaderRow, SquadWakeRow):
        await db.execute(delete(row).where(row.thread_key == thread_key))


async def drop_orphans(db: AsyncSession) -> None:
    """Delete what deleted squads left on their boards; the caller commits.

    SQLite may give the next squad the same row id, which must not bring an old
    board with it.

    Args:
        db: The open database session.
    """
    squads = select(SquadRow.id)
    for row in (SquadPostRow, SquadReaderRow, SquadTaskRow):
        await db.execute(delete(row).where(row.squad_id.not_in(squads)))
    posts = select(SquadPostRow.id)
    await db.execute(delete(SquadWakeRow).where(SquadWakeRow.post_id.not_in(posts)))


def _as_mail(thread_key: str, post: SquadPostRow, label: str) -> PeerMessageRow:
    """Show a post as mail to one reader; the row is never saved."""
    return PeerMessageRow(
        id=post.key,
        sender=post.author or "",
        recipient=thread_key,
        text=post.text,
        sender_label=label,
        created_at=post.created_at,
    )


async def unread_posts(db: AsyncSession, thread_key: str) -> list[PeerMessageRow]:
    """List the posts on a thread's board it has not read, its own left out.

    Args:
        db: The open database session.
        thread_key: The reading thread.

    Returns:
        Unsaved mail rows, oldest first, labelled as this thread reads them.
    """
    rows = await db.execute(
        select(SquadPostRow, func.coalesce(SquadWakeRow.label, SquadPostRow.label))
        .join(SquadReaderRow, SquadReaderRow.squad_id == SquadPostRow.squad_id)
        .outerjoin(
            SquadWakeRow,
            (SquadWakeRow.post_id == SquadPostRow.id)
            & (SquadWakeRow.thread_key == thread_key),
        )
        .where(
            SquadReaderRow.thread_key == thread_key,
            SquadPostRow.id > SquadReaderRow.read,
            SquadPostRow.author.is_distinct_from(thread_key),
        )
        .order_by(SquadPostRow.id)
    )
    return [_as_mail(thread_key, post, label) for post, label in rows]


async def posts_among(
    db: AsyncSession, thread_key: str, ids: Sequence[str]
) -> dict[str, bool]:
    """Tell which of some mail ids are posts, and whether each woke a thread.

    Args:
        db: The open database session.
        thread_key: The reading thread.
        ids: The ids of the mail, as :func:`unread_posts` and mail rows give them.
    """
    rows = await db.execute(
        select(SquadPostRow.key, SquadWakeRow.thread_key)
        .outerjoin(
            SquadWakeRow,
            (SquadWakeRow.post_id == SquadPostRow.id)
            & (SquadWakeRow.thread_key == thread_key),
        )
        .where(SquadPostRow.key.in_(ids))
    )
    return {key: woken is not None for key, woken in rows}


async def read_wakes(
    db: AsyncSession, thread_key: str, label: str, limit: int
) -> list[PeerMessageRow]:
    """List the last posts with one label that woke a thread and that it has read.

    Args:
        db: The open database session.
        thread_key: The reading thread.
        label: The sender label the thread reads them under.
        limit: How many to return at most.

    Returns:
        Unsaved mail rows, oldest first.
    """
    posts = await db.scalars(
        select(SquadPostRow)
        .join(SquadWakeRow, SquadWakeRow.post_id == SquadPostRow.id)
        .join(SquadReaderRow, SquadReaderRow.thread_key == SquadWakeRow.thread_key)
        .where(
            SquadWakeRow.thread_key == thread_key,
            SquadWakeRow.label == label,
            SquadPostRow.id <= SquadReaderRow.read,
        )
        .order_by(SquadPostRow.id.desc())
        .limit(limit)
    )
    return [_as_mail(thread_key, post, label) for post in posts][::-1]


def woken() -> Select[tuple[str]]:
    """Select the threads with a post they are to be woken for, still unread."""
    return select(SquadWakeRow.thread_key).join(
        SquadReaderRow,
        (SquadReaderRow.thread_key == SquadWakeRow.thread_key)
        & (SquadWakeRow.post_id > SquadReaderRow.read),
    )


def _position(thread_key: str) -> ScalarSelect[int]:
    """Select how far a thread has read the board: the last post id it read."""
    return (
        select(SquadReaderRow.read)
        .where(SquadReaderRow.thread_key == thread_key)
        .scalar_subquery()
    )


async def mark_posts_read(
    db: AsyncSession, thread_key: str, keys: Sequence[str]
) -> None:
    """Move a thread's read position past some posts; the caller commits.

    The wakes it passes get the time it read them, which a stop notice reads.

    Args:
        db: The open database session.
        thread_key: The reading thread.
        keys: What it read; ids that are no post on its board count for nothing.
    """
    last = (
        select(func.max(SquadPostRow.id))
        .where(
            SquadPostRow.key.in_(keys),
            SquadPostRow.squad_id == SquadReaderRow.squad_id,
        )
        .scalar_subquery()
    )
    await db.execute(
        update(SquadReaderRow)
        .where(SquadReaderRow.thread_key == thread_key, SquadReaderRow.read < last)
        .values(read=last)
        .execution_options(synchronize_session=False)
    )
    await db.execute(
        update(SquadWakeRow)
        .where(
            SquadWakeRow.thread_key == thread_key,
            SquadWakeRow.post_id <= _position(thread_key),
            SquadWakeRow.read_at.is_(None),
        )
        .values(read_at=time.time())
        .execution_options(synchronize_session=False)
    )


async def forget_read_wakes(db: AsyncSession, thread_key: str) -> None:
    """Drop the wakes a thread has already read; the caller commits.

    Args:
        db: The open database session.
        thread_key: The thread whose transcript is wiped.
    """
    await db.execute(
        delete(SquadWakeRow)
        .where(
            SquadWakeRow.thread_key == thread_key,
            SquadWakeRow.post_id <= _position(thread_key),
        )
        .execution_options(synchronize_session=False)
    )


class BoardStore:
    """Writes posts and reads a board back, one commit per operation."""

    def __init__(
        self,
        session_factory: SessionFactory,
        changed: Callable[[], None] = lambda: None,
    ) -> None:
        """Bind the store to a session factory.

        Args:
            session_factory: Opens one database session per operation.
            changed: Called after each post has committed.
        """
        self._factory = session_factory
        self._changed = changed

    async def insert(self, post: SquadPostRow, wakes: Mapping[str, str]) -> None:
        """Save a post and whom it wakes in one commit.

        Args:
            post: The post.
            wakes: Each thread it wakes, with the sender label it reads.
        """
        async with self._factory() as db:
            db.add(post)
            await db.flush()  # gives the row its id
            for thread_key, label in wakes.items():
                db.add(
                    SquadWakeRow(post_id=post.id, thread_key=thread_key, label=label)
                )
            await db.commit()
        self._changed()

    async def page(
        self, squad_id: int, limit: int, before: str | None = None
    ) -> list[SquadPostRow] | None:
        """Read part of a squad's board.

        Args:
            squad_id: The squad.
            limit: How many posts to return at most.
            before: Only posts older than the one with this key; None starts at
                the newest.

        Returns:
            The posts, oldest first; None when ``before`` is not on the board.
        """
        on_board = SquadPostRow.squad_id == squad_id
        async with self._factory() as db:
            query = select(SquadPostRow).where(on_board)
            if before is not None:
                start = await db.scalar(
                    select(SquadPostRow.id).where(on_board, SquadPostRow.key == before)
                )
                if start is None:
                    return None
                query = query.where(SquadPostRow.id < start)
            rows = await db.scalars(query.order_by(SquadPostRow.id.desc()).limit(limit))
            return list(rows)[::-1]

    async def owner_unread(self) -> set[int]:
        """List the squads with a session's post the owner has not read, by row id."""
        async with self._factory() as db:
            rows = await db.scalars(
                select(SquadRow.id)
                .join(SquadPostRow, SquadPostRow.squad_id == SquadRow.id)
                .where(
                    SquadPostRow.author.is_not(None),
                    SquadPostRow.id > SquadRow.owner_read,
                )
                .distinct()
            )
            return set(rows)

    async def set_owner_read(self, squad_id: int, key: str) -> None:
        """Move the owner's read mark forward to a post; never back.

        Args:
            squad_id: The squad.
            key: The newest post the owner has seen; one that is not on the board
                moves nothing.
        """
        read = (
            select(SquadPostRow.id)
            .where(SquadPostRow.squad_id == squad_id, SquadPostRow.key == key)
            .scalar_subquery()
        )
        had_news = squad_id in await self.owner_unread()
        async with self._factory() as db:
            moved = await db.scalar(
                update(SquadRow)
                .where(SquadRow.id == squad_id, SquadRow.owner_read < read)
                .values(owner_read=read)
                .returning(SquadRow.id)
                .execution_options(synchronize_session=False)
            )
            await db.commit()
        # Each call makes every tab refetch its list, so none where nothing was new.
        if moved is not None and had_news:
            self._changed()
