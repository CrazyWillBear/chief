"""iMessage adapter: a dumb pipe over the local Messages store, macOS-only.

Registration is darwin-gated in app wiring; the module is platform-neutral so
tests drive it with a fake chat.db and send runner. Inbound is a poll loop with
a persisted rowid cursor advanced at read, each row onto its thread's FIFO
worker, turns at most once (docs/LIFECYCLE.md).

Chief holds its own Apple ID, so the owner is an ordinary correspondent: their
texts are inbound rows, chief's replies are its own sends, which the poll never
reads. It can also poll the owner's store, read-only, for monitors.
"""

import asyncio
import logging
import sqlite3
import time
from collections.abc import Awaitable, Callable
from dataclasses import replace
from pathlib import Path

from chief.adapters.base import LEAD, OWNER, TURN_SENDERS, Adapter, Inject, Message
from chief.adapters.imessage_attachments import ImageStash, Labelled
from chief.adapters.imessage_cursor import RowCursor, Store
from chief.adapters.imessage_fifo import HandleTicketed, ThreadFifo, Track
from chief.adapters.imessage_held import HeldText, HeldTexts
from chief.adapters.imessage_send import (
    NO_ACCOUNT,
    SEND_TEXT_SCRIPT,
    TIMED_OUT,
    UNCONFIRMED,
    UNREACHABLE,
    RunJxa,
    run_jxa_subprocess,
)
from chief.adapters.imessage_store import (
    TAPBACK_ANSWERS,
    PolledRow,
    has_guid,
    own_text,
    read_up_to,
    sent_at,
    target_guid,
)
from chief.agent.restart_gate import RestartBoundary, TurnTicket
from chief.agent.text_owner import Unconfirmed
from chief.handover import DESKTOP_CLOSED
from chief.persistence.stopping import end_tasks, finish_tasks
from chief.policy import owner_audience

logger = logging.getLogger(__name__)

#: In the state folder: held texts, and why chief can't read its Messages.
HELD = "imessage_held.json"
PROBLEM = "imessage_problem"
_RETRY_SECONDS = 30.0
_LONGEST_RETRY_SECONDS = 3600.0


class IMessageAdapter(Adapter):
    """Polls the Messages store inbound; sends via OS automation outbound."""

    name = "imessage"

    def __init__(
        self,
        on_message: HandleTicketed,
        *,
        db_path: Path,
        cursor_path: Path,
        owner_handles: tuple[str, ...],
        state: Path,
        tell_owner: Callable[[str], Awaitable[bool]],
        poll_seconds: float = 2.0,
        run_jxa: RunJxa = run_jxa_subprocess,
        restart: RestartBoundary | None = None,
        resolve_approval: Callable[[Message], bool] | None = None,
        inject: Inject | None = None,
        owner_db_path: Path | None = None,
        self_handles: tuple[str, ...] = (),
        track: Track | None = None,
        stash: ImageStash | None = None,
        closed: bool = False,
        mark_read: Callable[[str, float], Awaitable[None]] | None = None,
    ) -> None:
        """Wire the adapter to its stores; nothing is read until :meth:`start`.

        Args:
            on_message: Coroutine run for each inbound message with its record.
            db_path: Chief's own ``chat.db``.
            cursor_path: File the rowid cursor is persisted in.
            owner_handles: The owner's handles.
            state: The folder the shell can't write: it keeps held texts, and why
                Messages can't be read.
            tell_owner: Reaches the owner without Messages, and says whether that
                was stored.
            poll_seconds: Delay between polls.
            run_jxa: Runs a JXA script for sending.
            restart: Boundary fired after each turn, if a restart was asked for.
            resolve_approval: Returns True when a message answers a pending
                approval card, consuming it.
            inject: Offers a message to its thread's running turn.
            owner_db_path: The owner's ``chat.db``, polled read-only so their
                monitors keep working; None to skip it.
            self_handles: Chief's own handles, to drop its replies seen from the
                owner's store.
            track: Records a message in flight as it is enqueued.
            stash: Stashes the owner's photos for a model to see.
            closed: Whether Messages can't run, with chief's desktop closed: nothing
                is read, and texts to the owner are held for a chief that can.
            mark_read: Moves a thread's read mark to an epoch time. A poll calls it
                once an owner has read further in their one-to-one thread;
                None to skip.
        """
        self._on_message = on_message
        self._db_path = db_path
        self._mark_read = mark_read
        # Per owner handle: the last mark saved, and the newest text they sent whose
        # mark is still to be saved (the cursor is past it, so no poll reads it again).
        self._marked: dict[str, float] = {}
        self._texted: dict[str, float] = {}
        # Per owner handle, when the last held text's send began.
        # ponytail: lost on restart, so an older read can then hide that text; keep
        # it beside the held texts if that ever shows.
        self._held_out: dict[str, float] = {}
        self._owner_handles = frozenset(owner_handles)
        self._self_handles = frozenset(self_handles)
        self._stash = stash  # the owner's photos, for a model to see
        self._photo_rows: set[tuple[str, int]] = set()  # owner photo turns queued
        self._poll_seconds = poll_seconds
        self._run_jxa = run_jxa
        # Drained at poll stage, ahead of the FIFO worker: a gated turn suspends
        # its worker awaiting the answer, so the answer must bypass the worker
        # or it deadlocks that thread until the card times out.
        self._resolve_approval = resolve_approval
        # Same bypass for texting's interrupt-by-default: an owner text landing
        # mid-turn goes to that turn, its leftover back through the FIFO.
        self._inject = inject
        self._tasks: list[asyncio.Task[None]] = []
        self._in_hand: list[asyncio.Task[None]] = []  # the row being queued, if any
        self._closed = closed
        self._held = HeldTexts(state / HELD)
        self._tell_owner = tell_owner
        self._problem = state / PROBLEM
        self._primed = False
        # The worker stashes a photo turn's photos as it starts: a photo still
        # downloading then holds up only its own thread, never the poll loop.
        self._fifo = ThreadFifo(self._deliver, restart, track)
        self._stores = [Store(db_path, RowCursor(cursor_path))]
        if owner_db_path is not None and owner_db_path != db_path:
            self._stores.append(
                Store(
                    owner_db_path,
                    RowCursor(cursor_path.with_name(cursor_path.name + ".owner")),
                    mine=False,
                )
            )

    async def start(self) -> None:
        """Prime every store's cursor and start the poll loop.

        While chief's own store can't be read, the loop keeps trying: the web page
        and the browser must not go with it.
        """
        if self._closed:
            return
        try:
            await self._prime()
        except Exception as exc:
            logger.exception("imessage is off: chief can't read its Messages")
            self._problem.parent.mkdir(parents=True, exist_ok=True)
            self._problem.write_text(f"{type(exc).__name__}: {exc}")
        self._tasks = [
            asyncio.create_task(self._poll_loop()),
            asyncio.create_task(self._send_held()),
        ]

    async def _prime(self) -> None:
        for store in list(self._stores):
            try:
                await asyncio.to_thread(store.prime)
            except Exception:
                if store.mine:
                    raise
                # The owner's store needs its own Full Disk Access grant and a
                # readable ~/Library/Messages (docs/OPERATIONS.md). Missing
                # either must cost chief that store, not the daemon — and with
                # it the web UI, which is the other half of the boot check.
                logger.exception("imessage: dropping unreadable %s", store.db_path)
                self._stores.remove(store)
        self._primed = True

    async def stop(self) -> None:
        """Stop the poll loop and every thread worker.

        The row in hand is queued first, unless that outlasts ``STOP_LIMIT``
        (twice that in a database call).
        """
        # Together: with a hanging database each takes its whole limit.
        in_hand = self._in_hand
        finishing = asyncio.create_task(finish_tasks(in_hand))
        await end_tasks(self._tasks)
        await finishing
        self._tasks = []
        if self._in_hand is not in_hand:  # the loop took one more before it ended
            await finish_tasks(self._in_hand)
        if any(row.cancelled() for row in self._in_hand):
            logger.error("imessage: the stop cut off a text before it was queued")
        await self._fifo.stop()

    async def send(self, thread_key: str, text: str) -> None:
        """Send a message to a handle; while Messages can't, keep one to the owner.

        Args:
            thread_key: Handle to send to.
            text: Message body.

        Raises:
            RuntimeError: If the send fails, Messages has no iMessage account or
                can't reach the handle over it, or Messages can't run and the
                handle isn't the owner's.
            Unconfirmed: Messages took it but never confirmed that it is out.
        """
        if self._closed:
            # Held, it would be dropped later, after its sender was told it went.
            if not self._is_owner(thread_key):
                raise RuntimeError(DESKTOP_CLOSED)
            self._held.add(thread_key, text)
            return
        outcome = await self._run_jxa(SEND_TEXT_SCRIPT, (thread_key, text))
        if outcome in (TIMED_OUT, UNCONFIRMED):
            raise Unconfirmed
        if outcome == NO_ACCOUNT:
            raise RuntimeError("Messages has no iMessage account, so nothing was sent")
        kind, _, tried = outcome.partition(": ")
        if kind == UNREACHABLE:
            raise RuntimeError(
                f"Messages can't reach {thread_key} over iMessage (tried {tried}), "
                "so nothing was sent"
            )

    async def _send_held(self) -> None:
        wait = _RETRY_SECONDS
        while True:
            try:
                if await self._held.send_all(self._send_one_held, self._give_up):
                    return
            except Exception:
                logger.exception("could not go through the held texts; trying again")
            await asyncio.sleep(wait)
            wait = min(2 * wait, _LONGEST_RETRY_SECONDS)

    async def _send_one_held(self, thread_key: str, text: str) -> None:
        # Nothing is auto-sent to anyone else (docs/SECURITY.md), and whose handle it
        # is may have changed since it was written.
        if self._is_owner(thread_key):
            self._held_out[thread_key] = time.time()
            await self.send(thread_key, text)
        else:
            logger.warning("dropped a held text: %s isn't the owner's", thread_key)

    def _is_owner(self, thread_key: str) -> bool:
        return owner_audience(self.name, thread_key, tuple(self._owner_handles))

    async def _give_up(self, held: HeldText) -> bool:
        why = (
            "was not confirmed by Messages, so it may not have gone out"
            if held.unconfirmed
            else "could not be sent for a day, so chief gave up on it"
        )
        return await self._tell_owner(
            f"This text to {held.thread_key} {why}:\n{held.text}"
        )

    async def _poll_loop(self) -> None:
        while not self._primed:
            await asyncio.sleep(_RETRY_SECONDS)
            try:
                await self._prime()
            except Exception as exc:
                logger.warning("imessage is still off: %s", exc)
            else:
                logger.info("imessage is on")
                self._problem.unlink(missing_ok=True)
        while True:
            try:
                await self.poll_once()
            except Exception:
                logger.exception("imessage poll tick failed")
            await asyncio.sleep(self._poll_seconds)

    async def poll_once(self) -> None:
        """Enqueue new rows onto their thread's worker without awaiting a turn.

        A slow or hung turn therefore cannot stall the poll loop. Then the owner's
        read marks move, also when a store could not be read.
        """
        try:
            await self._queue_new_rows()
        finally:
            await self._check_read()

    async def _queue_new_rows(self) -> None:
        for store in self._stores:
            for row in await asyncio.to_thread(store.fetch):
                # Its own task: a stop cancels this loop but lets the row finish.
                self._in_hand = [asyncio.create_task(self._queue_row(store, row))]
                await asyncio.shield(self._in_hand[0])

    async def _queue_row(self, store: Store, row: PolledRow) -> None:
        # The cursor is persisted at READ, before the turn runs: a crash drops
        # that row rather than answering it twice (at-most-once).
        rowid, sender, text, group_chat, date, guid, kind, target, origin = row
        store.advance(rowid)
        if not store.mine and sender in self._self_handles:
            # Chief's own reply, seen from the owner's side as an
            # ordinary inbound row. Polling it would answer itself.
            return
        if kind:
            # A tapback answers a card or nothing: it never runs a turn.
            answer = TAPBACK_ANSWERS.get(kind)
            if not store.mine or answer is None:
                return
            card = await _card_text(store.db_path, target_guid(target))
            reaction = self._message(sender, answer, group_chat, date)
            if card and self._resolve_approval is not None:
                self._resolve_approval(replace(reaction, replying_to=card))
            return
        if store.mine and group_chat is None and sender in self._owner_handles:
            # Writing to chief means the owner has read the chat up to here.
            newest = max(self._texted.get(sender, 0.0), sent_at(date))
            self._texted[sender] = newest
        labelled = Labelled(text)
        if self._stash is not None:
            owner = sender in self._owner_handles
            labelled = await asyncio.to_thread(
                self._stash.label, store.db_path, rowid, text, owner
            )
        if not labelled.text:
            return  # attachment-only row: attributedBody held no text
        if guid and await self._read_before(store, guid):
            return
        message = replace(
            self._message(sender, labelled.text, group_chat, date),
            store=str(store.db_path),
            rowid=rowid,
        )
        if origin and (card := await _card_text(store.db_path, origin)):
            message = replace(message, replying_to=card)
        photo = labelled.owner_photos and message.sender == OWNER
        if photo:
            self._photo_rows.add((message.store, rowid))
        if self._resolve_approval is not None and self._resolve_approval(message):
            return  # answered a pending card — bypass the FIFO worker
        # An injected turn carries text only: a photo turn queues.
        if (
            not photo
            and self._inject is not None
            and await self._inject(message, self._fifo.put)
        ):
            return  # taken by the thread's running turn
        self._fifo.put(message)

    async def _check_read(self) -> None:
        """Move each owner's read mark to the newest point they have read.

        That is the newest chief text they read on the phone, or their own text to
        chief when later. Only chief's own store is read: the owner's copy is not
        chief's to inspect. A mark that fails is tried again on the next poll.
        """
        if self._mark_read is None:
            return
        for handle in self._owner_handles:
            try:
                await self._move_mark(self._mark_read, handle)
            except Exception:
                logger.exception("imessage: could not move the read mark of %s", handle)

    async def _move_mark(
        self, mark_read: Callable[[str, float], Awaitable[None]], handle: str
    ) -> None:
        # A one-to-one thread is keyed by its handle (see _message).
        read = await asyncio.to_thread(read_up_to, self._db_path, handle)
        at = max(read or 0.0, self._texted.get(handle, 0.0))
        # A mark is a database write: a poll that finds nothing newer skips it.
        if at > self._marked.get(handle, 0.0):
            if not self._saw_held(handle, at):
                return
            await mark_read(handle, at)
            self._marked[handle] = at
        self._texted.pop(handle, None)

    def _saw_held(self, handle: str, at: float) -> bool:
        """Whether every held text to a handle was on its way out by ``at``."""
        # The page dates a held text from when it was held: a mark between that and
        # its send would hide a text that never reached the phone.
        return at >= self._held_out.get(handle, 0.0) and not self._held.waiting(handle)

    def _message(
        self, sender: str, text: str, group_chat: str | None, date: int
    ) -> Message:
        """Build the message a row delivers."""
        # An SMS alphanumeric sender ID can spell "owner"; it must never be read so.
        raw = f"handle:{sender}" if sender in (*TURN_SENDERS, LEAD) else sender
        # A group threads on its chat, not on whoever spoke, and keeps the raw
        # sender even for an owner handle: "owner" would take the dispatcher's
        # owner path, replying to a group thread_key the one-to-one send path
        # cannot address — and would let anyone in the group present as the
        # owner (docs/SECURITY.md).
        is_group = group_chat is not None
        return Message(
            channel=self.name,
            sender=OWNER if sender in self._owner_handles and not is_group else raw,
            thread_key=raw if group_chat is None else group_chat,
            text=text,
            at=sent_at(date),  # when it was sent, not polled: a backlog is old news
            is_group=is_group,
        )

    async def _read_before(self, store: Store, guid: str) -> bool:
        """Say whether the other store's poll already read this message."""
        # A group chat both accounts are in holds every message once per store,
        # under different rowids but one guid (matching on text would also drop
        # a second person typing "ok"). Whichever copy is read first wins;
        # saved positions outlive a restart, so the check does too.
        for other in self._stores:
            if other is store:
                continue
            try:
                if await asyncio.to_thread(
                    has_guid, other.db_path, guid, other.base, other.position
                ):
                    return True
            except sqlite3.Error:
                # The cursor is already past this row: a lost lookup must not
                # lose the message too. The worst case is one duplicate.
                logger.exception("imessage: guid lookup in %s failed", other.db_path)
        return False

    async def _deliver(self, message: Message, ticket: TurnTicket) -> None:
        """The worker's delivery: an owner photo turn's photos stash here."""
        key = (message.store, message.rowid)
        if key in self._photo_rows and self._stash is not None:
            self._photo_rows.discard(key)
            message = await asyncio.to_thread(self._stash.attach, message)
        await self._on_message(message, ticket)

    async def drain(self) -> None:
        """Block until every per-thread queue is empty (test seam)."""
        await self._fifo.drain()


async def _card_text(db_path: Path, guid: str) -> str | None:
    """Read the message chief sent that a row reacts or replies to, if it did."""
    try:
        return await asyncio.to_thread(own_text, db_path, guid)
    except sqlite3.Error:
        logger.exception("imessage: card lookup in %s failed", db_path)
        return None
