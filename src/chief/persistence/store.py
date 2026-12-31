"""Message store: per-thread transcripts, over the mail that enters them."""

from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import ColumnElement, Select, String, and_, delete, func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from chief.agent.compaction_keep import is_note
from chief.persistence.mail import MailStore, forget_read, mark_read
from chief.persistence.membership import leave
from chief.persistence.models import (
    FinishedSessionRow,
    MessageRow,
    OpenCardRow,
    PeerMessageRow,
    SessionRow,
)
from chief.provider.base import SENDER_KEY
from chief.provider.images import CARD_ID_KEY, MAIL_ID_KEY, SENT_AT_KEY

# A row's only_for: folded off the page (the page shows it above a line), or a
# copy only the model reads (the page shows the original above the line).
_PAGE_ONLY = "page"
_MODEL_ONLY = "model"
# How many older rows one page step loads.
_OLDER_STEP = 100
# The rows the model reads; the page reads the rest but its copies.
_MODEL_VIEW = MessageRow.only_for.is_distinct_from(_PAGE_ONLY)


@dataclass(frozen=True)
class Stretch:
    """A run of a thread's rows for the page, oldest first."""

    messages: list[dict[str, Any]]
    # The id of the run's oldest row; None when the run is empty.
    first_id: int | None
    # Whether folded rows older than this run exist, so the page can load another.
    older: bool


def _rows(thread_key: str, *where: ColumnElement[bool]) -> Select[tuple[MessageRow]]:
    return (
        select(MessageRow)
        .where(MessageRow.thread_key == thread_key, *where)
        .order_by(MessageRow.id)
    )


async def _folded_before(db: AsyncSession, thread_key: str, before: int | None) -> bool:
    if before is None:
        return False
    found = await db.scalar(
        select(MessageRow.id)
        .where(
            MessageRow.thread_key == thread_key,
            MessageRow.only_for == _PAGE_ONLY,
            MessageRow.id < before,
        )
        .limit(1)
    )
    return found is not None


class MessageStore(MailStore):
    """Reads and writes session transcripts, one commit per operation."""

    async def ensure_session(
        self,
        thread_key: str,
        channel: str,
        stream_policy: dict[str, Any] | None = None,
    ) -> bool:
        """Create the session row if this thread has never been seen.

        Args:
            thread_key: The thread's key.
            channel: The thread's origin channel.
            stream_policy: Seeds the per-thread override at creation only; an
                existing row keeps whatever policy it already has.

        Returns:
            True when a new row was created, False when the thread already
            existed (so a caller can tell the agent its policy was not applied).
        """
        async with self._factory() as db:
            if await db.get(SessionRow, thread_key) is None:
                owner = self._owner_thread(channel, thread_key) or None
                db.add(
                    SessionRow(
                        thread_key=thread_key,
                        channel=channel,
                        stream_policy=stream_policy,
                        shielded=owner,
                        verified=owner,
                        # The epoch: a new chat is unread from its first message.
                        read_to=datetime.fromtimestamp(0, UTC),
                    )
                )
                await db.commit()
                return True
            return False

    async def has_sessions(self) -> bool:
        """Report whether any thread has ever existed; False means a fresh install."""
        async with self._factory() as db:
            row = await db.scalar(select(SessionRow.thread_key).limit(1))
            return row is not None

    async def list_sessions(self) -> list[dict[str, Any]]:
        """List every thread with its channel, message count and activity.

        Returns:
            One dict per thread, newest activity first; a thread with no
            messages yet falls back to its creation time so it still sorts.
        """
        async with self._factory() as db:
            rows = await db.execute(
                select(
                    SessionRow.thread_key,
                    SessionRow.channel,
                    SessionRow.created_at,
                    SessionRow.shielded,
                    SessionRow.error,
                    SessionRow.verified,
                    func.count(MessageRow.id),
                    func.max(MessageRow.created_at),
                )
                .outerjoin(
                    MessageRow,
                    and_(MessageRow.thread_key == SessionRow.thread_key, _MODEL_VIEW),
                )
                .group_by(SessionRow.thread_key)
            )
            sessions = [
                {
                    "thread": thread_key,
                    "channel": channel,
                    "count": count,
                    "last": (last or created).isoformat(),
                    "shielded": bool(shielded),
                    "error": error,
                    "verified": bool(verified),
                }
                for (
                    thread_key,
                    channel,
                    created,
                    shielded,
                    error,
                    verified,
                    count,
                    last,
                ) in rows
            ]
        sessions.sort(key=lambda item: item["last"], reverse=True)
        return sessions

    async def resolve_wake_target(
        self, target: str | None, default_channel: str, default_thread: str
    ) -> tuple[str, str] | None:
        """Pick the (channel, thread) a monitor or schedule should wake.

        No target means the caller's own thread. A named target must already be
        a known session; its own channel is used, so the wake routes to the
        adapter that owns it.

        Args:
            target: The named wake target, if any.
            default_channel: The caller's channel, used when there is no target.
            default_thread: The caller's thread, used when there is no target.

        Returns:
            The ``(channel, thread)`` pair, or None if the target names no
            existing session.
        """
        # None lets the caller report an error rather than silently creating a
        # new (possibly external) recipient.
        if not target:
            return default_channel, default_thread
        channel = await self.channel(target)
        if channel is None:
            return None
        return channel, target

    async def append(self, thread_key: str, messages: list[dict[str, Any]]) -> None:
        """Persist new transcript entries for a thread.

        An entry read from the thread's mail or its squad's board marks that
        read in the same commit, so a crash can neither lose it nor deliver it twice.
        An approval card's outcome forgets the card's open row in that same commit,
        so a restart never tells the session of a card it has already heard.

        Args:
            thread_key: The thread's key.
            messages: The wire messages to append, in order.
        """
        async with self._factory() as db:
            for message in messages:
                db.add(MessageRow(thread_key=thread_key, message=message))
            if any(m.get(SENDER_KEY) == "owner" for m in messages):
                await db.execute(
                    update(SessionRow)
                    .where(SessionRow.thread_key == thread_key)
                    .values(owner_typed=True)
                )
            if read := [m[MAIL_ID_KEY] for m in messages if MAIL_ID_KEY in m]:
                await mark_read(db, thread_key, read)
            if closed := [m[CARD_ID_KEY] for m in messages if CARD_ID_KEY in m]:
                await db.execute(delete(OpenCardRow).where(OpenCardRow.id.in_(closed)))
            await db.commit()

    async def replace(self, thread_key: str, messages: list[dict[str, Any]]) -> None:
        """Swap a thread's whole persisted transcript in one commit.

        The messages that end the new transcript and already end the stored one
        keep their times. Each other new message (a compaction's note) takes the
        time of the last stored message it replaced, or now if it replaced none.

        Args:
            thread_key: The thread's key.
            messages: The wire messages that become the whole transcript.
        """
        async with self._factory() as db:
            stored = list(
                await db.scalars(
                    select(MessageRow)
                    .where(MessageRow.thread_key == thread_key)
                    .order_by(MessageRow.id)
                )
            )
            kept = 0
            while (
                kept < min(len(stored), len(messages))
                and stored[-1 - kept].message == messages[-1 - kept]
            ):
                kept += 1
            replaced = len(stored) - kept
            fresh = stored[replaced - 1].created_at if replaced else datetime.now(UTC)
            times = [fresh] * (len(messages) - kept) + [
                row.created_at for row in stored[replaced:]
            ]
            await db.execute(
                delete(MessageRow).where(MessageRow.thread_key == thread_key)
            )
            for message, at in zip(messages, times, strict=True):
                db.add(
                    MessageRow(thread_key=thread_key, message=message, created_at=at)
                )
            await db.commit()

    async def shorten(
        self, thread_key: str, messages: list[dict[str, Any]], tail: int
    ) -> None:
        """Shorten a thread's model view to ``messages``, folding the rest for the page.

        The folded rows stay for the page. A model-only copy is dropped, since the
        page has its original, and so is a leading note from an earlier version, so
        the chat gets no line for it. The new note and copies take the time of the
        last folded row, or now; the kept tail keeps its times.

        Args:
            thread_key: The thread's key.
            messages: The new model view: the note, then model-only copies, then the
                last ``tail`` messages, which are the kept tail.
            tail: How many of the stored model view's last rows are kept.
        """
        async with self._factory() as db:
            stored = list(await db.scalars(_rows(thread_key, _MODEL_VIEW)))
            floor = await db.scalar(
                select(func.min(MessageRow.id)).where(
                    MessageRow.thread_key == thread_key
                )
            )
            cut = len(stored) - tail
            for row in stored[:cut]:
                if row.only_for == _MODEL_ONLY or (
                    row.id == floor and is_note(row.message)
                ):
                    await db.delete(row)
                else:
                    row.only_for = _PAGE_ONLY
            fresh = stored[cut - 1].created_at if cut else datetime.now(UTC)
            kept = stored[cut:]
            for row in kept:
                await db.delete(row)
            head = len(messages) - tail
            new = [
                (message, fresh, None if index == 0 else _MODEL_ONLY)
                for index, message in enumerate(messages[:head])
            ]
            new += [
                (message, row.created_at, row.only_for)
                for message, row in zip(messages[head:], kept, strict=True)
            ]
            for message, at, only_for in new:
                db.add(
                    MessageRow(
                        thread_key=thread_key,
                        message=message,
                        created_at=at,
                        only_for=only_for,
                    )
                )
            await db.commit()

    async def clear(self, thread_key: str) -> None:
        """Wipe a thread's transcript but keep its session row and unread mail.

        Args:
            thread_key: The thread's key.
        """
        async with self._factory() as db:
            await db.execute(
                delete(MessageRow).where(MessageRow.thread_key == thread_key)
            )
            # Mail already read was part of that transcript.
            await forget_read(db, thread_key)
            # The error was the last turn's, which the clear wipes too.
            await db.execute(
                update(SessionRow)
                .where(SessionRow.thread_key == thread_key)
                .values(error=None)
            )
            await db.commit()

    async def delete_session(self, thread_key: str) -> None:
        """Delete a thread's session row, transcript, mail and place in a squad.

        Sessions that reached the owner through it do so themselves again.

        Args:
            thread_key: The thread's key.
        """
        async with self._factory() as db:
            await db.execute(
                delete(MessageRow).where(MessageRow.thread_key == thread_key)
            )
            await db.execute(
                delete(PeerMessageRow).where(PeerMessageRow.recipient == thread_key)
            )
            await db.execute(
                delete(SessionRow).where(SessionRow.thread_key == thread_key)
            )
            await db.execute(
                update(SessionRow)
                .where(SessionRow.proxy == thread_key)
                .values(proxy=None)
            )
            await db.execute(
                update(SessionRow)
                .where(SessionRow.made_by == thread_key)
                .values(made_by=None)
            )
            await leave(db, thread_key)
            await db.execute(
                delete(FinishedSessionRow).where(
                    FinishedSessionRow.thread_key == thread_key
                )
            )
            await db.commit()

    async def last_message_at(self, thread_key: str) -> float | None:
        """Find when a thread's transcript last got a message.

        Args:
            thread_key: The thread's key.

        Returns:
            Epoch seconds of its newest message, or None when it has none.
        """
        async with self._factory() as db:
            last = await db.scalar(
                select(func.max(MessageRow.created_at)).where(
                    MessageRow.thread_key == thread_key, _MODEL_VIEW
                )
            )
        # SQLite drops the zone; the column holds UTC.
        return None if last is None else last.replace(tzinfo=UTC).timestamp()

    async def timed_messages(
        self, thread_key: str
    ) -> list[tuple[float, dict[str, Any]]]:
        """Reload a thread's transcript with when each message was written.

        Args:
            thread_key: The thread's key.

        Returns:
            Epoch seconds and the wire message, oldest first.
        """
        async with self._factory() as db:
            rows = await db.scalars(_rows(thread_key, _MODEL_VIEW))
            # SQLite drops the zone; the column holds UTC.
            return [
                (row.created_at.replace(tzinfo=UTC).timestamp(), dict(row.message))
                for row in rows
            ]

    async def load(self, thread_key: str) -> list[dict[str, Any]]:
        """Reload a thread's transcript in insertion order.

        Args:
            thread_key: The thread's key.

        Returns:
            The wire messages, oldest first.
        """
        async with self._factory() as db:
            rows = await db.scalars(_rows(thread_key, _MODEL_VIEW))
            return [dict(row.message) for row in rows]

    async def unseen(self) -> dict[str, list[dict[str, Any]]]:
        """Each chat's messages newer than its read mark, oldest first.

        The result of a text to the owner counts from when it was sent, not stored.

        Returns:
            Thread key to its unread wire messages; chats with none are absent.
        """
        async with self._factory() as db:
            # A NULL mark compares false, so a chat with no mark has nothing unseen.
            rows = await db.execute(
                select(MessageRow.thread_key, MessageRow.message, SessionRow.read_to)
                .join(SessionRow, SessionRow.thread_key == MessageRow.thread_key)
                .where(MessageRow.created_at > SessionRow.read_to, _MODEL_VIEW)
                .order_by(MessageRow.id)
            )
            unseen: dict[str, list[dict[str, Any]]] = {}
            for thread_key, message, read_to in rows:
                sent = message.get(SENT_AT_KEY)
                # SQLite drops the zone; the column holds UTC.
                if sent is not None and (
                    datetime.fromtimestamp(sent, UTC) <= read_to.replace(tzinfo=UTC)
                ):
                    continue
                unseen.setdefault(thread_key, []).append(dict(message))
            return unseen

    async def shown(self, thread_key: str) -> Stretch:
        """The short version the page shows: every row the model reads, not its copies.

        Args:
            thread_key: The thread's key.

        Returns:
            The rows oldest first, and whether folded rows sit above them.
        """
        async with self._factory() as db:
            rows = list(
                await db.scalars(_rows(thread_key, MessageRow.only_for.is_(None)))
            )
            first = rows[0].id if rows else None
            return Stretch(
                messages=[dict(row.message) for row in rows],
                first_id=first,
                older=await _folded_before(db, thread_key, first),
            )

    async def shown_before(
        self,
        thread_key: str,
        before: int,
        since: int | None = None,
        size: int = _OLDER_STEP,
    ) -> Stretch:
        """Load one step of the folded rows above a point, oldest first.

        A step whose oldest row is a tool result also takes the rows above it, so a
        call and its result never part.

        Args:
            thread_key: The thread's key.
            before: Only rows with ids below this.
            since: When given, only rows with ids from this up.
            size: The rows to load per batch.

        Returns:
            The step, and whether folded rows older than it exist.
        """
        async with self._factory() as db:
            rows: list[MessageRow] = []
            cursor = before
            while True:
                query = (
                    select(MessageRow)
                    .where(
                        MessageRow.thread_key == thread_key,
                        MessageRow.only_for == _PAGE_ONLY,
                        MessageRow.id < cursor,
                    )
                    .order_by(MessageRow.id.desc())
                    .limit(size)
                )
                if since is not None:
                    query = query.where(MessageRow.id >= since)
                batch = list(await db.scalars(query))
                rows += batch
                if not batch or rows[-1].message.get("role") != "tool":
                    break
                cursor = rows[-1].id
            rows.reverse()
            first = rows[0].id if rows else None
            return Stretch(
                messages=[dict(row.message) for row in rows],
                first_id=first,
                older=await _folded_before(db, thread_key, first),
            )

    async def call_messages(
        self, thread_key: str, call_id: str
    ) -> list[dict[str, Any]]:
        """Every row, folded or not, whose text mentions a tool call's id.

        Args:
            thread_key: The thread's key.
            call_id: The tool call's id.

        Returns:
            The matching wire messages, oldest first.
        """
        async with self._factory() as db:
            rows = await db.scalars(
                select(MessageRow.message)
                .where(
                    MessageRow.thread_key == thread_key,
                    MessageRow.message.cast(String).contains(call_id, autoescape=True),
                )
                .order_by(MessageRow.id)
            )
            return [dict(message) for message in rows]
