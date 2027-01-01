"""What waits to enter a thread's transcript: its mail and its squad's posts.

Mail is a ``peer_messages`` row per receiver; a post is one row for the whole
squad (``chief.persistence.board``). A reader sees both as mail.
"""

import time
from collections.abc import Sequence
from datetime import UTC
from heapq import merge
from operator import attrgetter

from sqlalchemy import (
    ColumnElement,
    and_,
    delete,
    func,
    literal_column,
    or_,
    select,
    text,
    update,
)
from sqlalchemy.ext.asyncio import AsyncSession

from chief.persistence.board import (
    forget_read_wakes,
    mark_posts_read,
    read_wakes,
    unread_posts,
    woken,
)
from chief.persistence.models import (
    CHIEF,
    GATED_CALL,
    PEER,
    Base,
    DirectRow,
    FinishedSessionRow,
    PeerMessageRow,
    SessionRow,
    SquadMemberRow,
    SquadPostRow,
    SquadReaderRow,
    SquadWakeRow,
)
from chief.persistence.settings import SessionSettings

_ARRIVAL = attrgetter("created_at")


def _unread_by(thread_key: str) -> tuple[ColumnElement[bool], ColumnElement[bool]]:
    """Match the mail a thread has not read yet."""
    return (
        PeerMessageRow.recipient == thread_key,
        PeerMessageRow.delivered_at.is_(None),
    )


# A note (``wake = false``) is read at its recipient's next turn, never a wake.
_WAKES = PeerMessageRow.wake.is_not(False)


async def mark_read(db: AsyncSession, thread_key: str, ids: Sequence[str]) -> None:
    """Mark mail and posts as in a thread's transcript; the caller commits.

    Args:
        db: The open database session.
        thread_key: The reading thread.
        ids: The ids of what it read.
    """
    await db.execute(
        update(PeerMessageRow)
        .where(PeerMessageRow.id.in_(ids), *_unread_by(thread_key))
        .values(delivered_at=time.time())
    )
    await mark_posts_read(db, thread_key, ids)


async def drop_between(db: AsyncSession, squad_id: int, to: str | None = None) -> None:
    """Cut the mail between the members of a closed squad; the caller commits.

    Unread mail that carries a member's words or news is deleted, never marked
    read: read mail counts as something its session was told. Their asks to
    hear of each other's stop go too.

    Args:
        db: The open database session.
        squad_id: The squad.
        to: The one member to do this for, as it has just become one; None for all.
    """
    members = list(
        await db.scalars(
            select(SquadMemberRow.thread_key).where(SquadMemberRow.squad_id == squad_id)
        )
    )
    them = members if to is None else [to]
    finished = select(FinishedSessionRow.thread_key).where(
        FinishedSessionRow.squad_key.startswith(f"{squad_id}@")
    )
    sibling = or_(
        PeerMessageRow.sender.in_(members), PeerMessageRow.sender.in_(finished)
    )
    # Besides its own mail: a notice of its stop or finish, and what chief sends
    # in a session's name (a task's result, a stop asked to be told of).
    news = or_(
        sibling,
        PeerMessageRow.squad_key.is_not(None),
        and_(PeerMessageRow.sender == CHIEF, PeerMessageRow.sender_label == PEER),
    )
    await db.execute(
        delete(PeerMessageRow).where(
            PeerMessageRow.recipient.in_(them),
            news,
            PeerMessageRow.delivered_at.is_(None),
        )
    )
    asked = or_(
        and_(PeerMessageRow.recipient.in_(them), sibling),
        and_(PeerMessageRow.sender.in_(them), PeerMessageRow.recipient.in_(members)),
    )
    await db.execute(update(PeerMessageRow).where(asked).values(tell_on_stop=None))


async def forget_read(db: AsyncSession, thread_key: str) -> None:
    """Drop the mail and wakes a thread has read; the caller commits.

    Args:
        db: The open database session.
        thread_key: The thread whose transcript is wiped.
    """
    await db.execute(
        delete(PeerMessageRow).where(
            PeerMessageRow.recipient == thread_key,
            PeerMessageRow.delivered_at.is_not(None),
        )
    )
    await forget_read_wakes(db, thread_key)


async def _posted(db: AsyncSession, member: str, leader: str) -> float | None:
    """Find when a member last posted to the board in a way that woke its leader."""
    posted: float | None = await db.scalar(
        select(func.max(SquadPostRow.created_at))
        .join(SquadWakeRow, SquadWakeRow.post_id == SquadPostRow.id)
        .where(
            SquadPostRow.author == member,
            SquadWakeRow.thread_key == leader,
        )
    )
    return posted


async def _drop_undeliverable(db: AsyncSession, added: Sequence[Base]) -> None:
    """Take back the messages just added whose recipient has no chat."""
    # A deleted chat's late mail would be read by a new chat of the same name. The
    # flush takes sqlite's write lock, so no delete can commit between it and ours.
    await db.flush()
    mail_ids = [row.id for row in added if isinstance(row, PeerMessageRow)]
    await db.execute(
        delete(PeerMessageRow).where(
            PeerMessageRow.id.in_(mail_ids),
            PeerMessageRow.recipient.not_in(select(SessionRow.thread_key)),
        )
    )


class MailStore(SessionSettings):
    """Saves mail and lists what each thread has and has not read."""

    async def save_mail(self, mail: PeerMessageRow) -> None:
        """Save a message to a session, unread.

        Args:
            mail: The message row.
        """
        await self.save_mails([mail])

    async def save_mails(self, mails: Sequence[Base]) -> None:
        """Save rows, messages unread, all or none.

        A message to a thread with no session row is left out.

        Args:
            mails: The rows, saved in one transaction: a send's copies and its
                owner's log row.
        """
        async with self._factory() as db:
            db.add_all(mails)
            await _drop_undeliverable(db, mails)
            await db.commit()

    async def watchers(self, thread_key: str) -> list[PeerMessageRow]:
        """List the messages asking to be told when a thread next stops.

        Only those the thread has read: an unread ask has not reached it yet.

        Args:
            thread_key: The thread that was asked about.
        """
        async with self._factory() as db:
            rows = await db.scalars(
                select(PeerMessageRow).where(
                    PeerMessageRow.recipient == thread_key,
                    PeerMessageRow.tell_on_stop.is_(True),
                    PeerMessageRow.delivered_at.is_not(None),
                )
            )
            return list(rows)

    async def answer_watches(
        self, asks: list[PeerMessageRow], notices: list[PeerMessageRow]
    ) -> None:
        """Save the stop notices for asks and clear those asks, in one commit.

        Args:
            asks: The asks answered, each cleared so it is told once only.
            notices: The notices to save, unread.
        """
        async with self._factory() as db:
            db.add_all(notices)
            await _drop_undeliverable(db, notices)
            await db.execute(
                update(PeerMessageRow)
                .where(PeerMessageRow.id.in_([ask.id for ask in asks]))
                .values(tell_on_stop=None)
            )
            await db.commit()

    async def unread_mail(self, thread_key: str) -> list[PeerMessageRow]:
        """List the messages and squad posts a thread has not read yet.

        Args:
            thread_key: The receiving thread's key.

        Returns:
            The rows, oldest first.
        """
        async with self._factory() as db:
            rows = await db.scalars(
                select(PeerMessageRow)
                .where(*_unread_by(thread_key))
                .order_by(PeerMessageRow.created_at, literal_column("rowid"))
            )
            posts = await unread_posts(db, thread_key)
            # Merged, not sorted: posts must stay in board order even if the
            # clock stepped back, as storing one marks all before it read.
            return list(merge(rows, posts, key=_ARRIVAL))

    async def messaged(self, sender: str, recipient: str) -> bool:
        """Tell whether a session has ever sent a message to another.

        Args:
            sender: The session that may have written.
            recipient: The session it may have written to, under any of ``to``,
                ``cc`` or ``bcc``.
        """
        # Each name under a send's to, cc or bcc list, matched as a whole value.
        named = text(
            "EXISTS (SELECT 1 FROM json_each(squad_direct_log.recipients) AS field,"
            " json_each(field.value) AS name WHERE name.value = :recipient)"
        ).bindparams(recipient=recipient)
        async with self._factory() as db:
            sent = select(DirectRow.id).where(DirectRow.sender == sender, named)
            if await db.scalar(sent.limit(1)) is not None:
                return True
            wrote = select(PeerMessageRow.id).where(
                PeerMessageRow.sender == sender, PeerMessageRow.recipient == recipient
            )
            return await db.scalar(wrote.limit(1)) is not None

    async def direct_log(
        self, squad_key: str, limit: int
    ) -> tuple[list[DirectRow], bool]:
        """Read a squad's newest logged sends, oldest first.

        Args:
            squad_key: The squad's key.
            limit: How many sends to return at most; at least 1.

        Returns:
            The sends, and whether older ones are left.
        """
        async with self._factory() as db:
            logged = select(DirectRow).where(DirectRow.squad_key == squad_key)
            # One more than the limit, to know whether an older send is left.
            newest = logged.order_by(DirectRow.id.desc()).limit(limit + 1)
            rows = list((await db.scalars(newest)).all())
        rows.reverse()
        return rows[-limit:], len(rows) > limit

    async def owes_wake(self, thread_key: str) -> bool:
        """Tell whether something unread is meant to start a turn on a thread.

        A post that does not mention it waits for its next turn instead.

        Args:
            thread_key: The receiving thread's key.
        """
        async with self._factory() as db:
            mail = select(PeerMessageRow.id).where(*_unread_by(thread_key), _WAKES)
            if await db.scalar(mail.limit(1)) is not None:
                return True
            mine = woken().where(SquadReaderRow.thread_key == thread_key)
            return await db.scalar(mine.limit(1)) is not None

    async def owes_report(
        self,
        member: str,
        leader: str,
        report_as: str,
        briefed_by: str | None = None,
    ) -> bool:
        """Report whether a squad member owes its leader a stop notice.

        It does when the member has read something from the leader since the
        leader last heard from it, and since it joined the squad. Mail from the
        leader counts once read, and so does a group chat post of the leader's that
        woke the member. The leader hears from the member by a message, a notice
        under ``report_as``, or a group chat post of the member's that woke it.

        Args:
            member: The member's thread key.
            leader: The squad leader's thread key.
            report_as: The sender a notice for this stop would carry.
            briefed_by: Another sender whose mail counts as the leader's.

        Returns:
            True when a notice is owed.
        """
        async with self._factory() as db:
            mail = await db.scalar(
                select(func.max(PeerMessageRow.delivered_at)).where(
                    PeerMessageRow.sender.in_((leader, briefed_by or leader)),
                    PeerMessageRow.recipient == member,
                )
            )
            woke = await db.scalar(
                select(func.max(SquadWakeRow.read_at))
                .join(SquadPostRow, SquadPostRow.id == SquadWakeRow.post_id)
                .where(
                    SquadWakeRow.thread_key == member,
                    SquadPostRow.author == leader,
                )
            )
            heard = await db.scalar(
                select(func.max(PeerMessageRow.created_at)).where(
                    PeerMessageRow.recipient == leader,
                    PeerMessageRow.sender.in_((member, report_as)),
                )
            )
            posted = await _posted(db, member, leader)
            joined = await db.scalar(
                select(SquadMemberRow.created_at).where(
                    SquadMemberRow.thread_key == member
                )
            )
        # SQLite drops the zone; the column holds UTC. A session outside a squad has
        # no join time, so its mail alone decides.
        joined_at = joined.replace(tzinfo=UTC).timestamp() if joined else 0.0
        read = max(mail or 0.0, woke or 0.0)
        return read > max(heard or 0.0, posted or 0.0, joined_at)

    async def heard_from(self, member: str, leader: str) -> float | None:
        """Find when a squad member last reached its leader.

        That is a message the member sent, a stop notice it sent as
        ``member (reason)``, or a board post of its that woke the leader.

        Args:
            member: The member's thread key.
            leader: The squad leader's thread key.

        Returns:
            Epoch seconds of the latest such message, or None when there is none.
        """
        # Matched exactly: a LIKE would let "_" or "%" in a key match other threads.
        notice = and_(
            func.substr(PeerMessageRow.sender, 1, len(member) + 2) == f"{member} (",
            PeerMessageRow.sender.endswith(")"),
            # Matched as a fixed text, so a "%" or "_" in a key cannot match it.
            ~PeerMessageRow.sender.contains(GATED_CALL),
        )
        async with self._factory() as db:
            mail = await db.scalar(
                select(func.max(PeerMessageRow.created_at)).where(
                    PeerMessageRow.recipient == leader,
                    or_(PeerMessageRow.sender == member, notice),
                )
            )
            posted = await _posted(db, member, leader)
        return max((t for t in (mail, posted) if t is not None), default=None)

    async def read_mail(
        self, thread_key: str, label: str, limit: int
    ) -> list[PeerMessageRow]:
        """List the last messages with one sender label that a thread has read.

        A squad post counts if it woke the thread. Compaction does not touch
        them; ``clear`` drops them.

        Args:
            thread_key: The receiving thread's key.
            label: The sender label (``provider.base.SENDER_KEY``).
            limit: How many to return at most.

        Returns:
            The rows, oldest first.
        """
        async with self._factory() as db:
            rows = await db.scalars(
                select(PeerMessageRow)
                .where(
                    PeerMessageRow.recipient == thread_key,
                    PeerMessageRow.sender_label == label,
                    PeerMessageRow.delivered_at.is_not(None),
                )
                .order_by(
                    PeerMessageRow.created_at.desc(), literal_column("rowid").desc()
                )
                .limit(limit)
            )
            posts = await read_wakes(db, thread_key, label, limit)
            return list(merge(list(rows)[::-1], posts, key=_ARRIVAL))[-limit:]

    async def unread_threads(self) -> list[tuple[str, str]]:
        """List the existing threads with something unread that is to wake them.

        Returns:
            One ``(thread_key, channel)`` pair per thread.
        """
        async with self._factory() as db:
            unread = select(PeerMessageRow.recipient).where(
                PeerMessageRow.delivered_at.is_(None), _WAKES
            )
            rows = await db.execute(
                select(SessionRow.thread_key, SessionRow.channel).where(
                    or_(
                        SessionRow.thread_key.in_(unread),
                        SessionRow.thread_key.in_(woken()),
                    )
                )
            )
            return [(thread_key, channel) for thread_key, channel in rows]
