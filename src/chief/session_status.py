"""The one status each chat shows, with its reason, and when a change is pushed.

The order is fixed: needs you, error, working, stopped, waiting, idle. Each chat's
status is computed from the state at that moment and pushed only when it changes, so
a page never has to guess it.
"""

import asyncio
import logging
from collections import defaultdict
from collections.abc import Awaitable, Callable, Coroutine, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

from chief.approvals import Card
from chief.persistence.squads import Squad
from chief.squads.roster import squad_of
from chief.squads.text import short_name

NEEDS_YOU = "needs_you"
ERROR = "error"
WORKING = "working"
STOPPED = "stopped"
WAITING = "waiting"
IDLE = "idle"

# A reason is one line in the sidebar; a longer one is cut with an ellipsis.
REASON_MAX = 100

Status = tuple[str, str]

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class Board:
    """What the statuses read, gathered once for a whole update.

    Attributes:
        squads: Every squad.
        cards: Every open approval card.
        busy: Threads with a turn in flight.
        subagents: Threads with a subagent running or finishing.
        held: Each leader's thread to the members whose unread mail waits for it.
    """

    squads: list[Squad]
    cards: list[Card]
    busy: frozenset[str]
    subagents: frozenset[str]
    held: Mapping[str, Sequence[str]] = field(default_factory=dict)


def cut_line(text: str, limit: int = REASON_MAX) -> str:
    """Make a text one line and cut it to a length, with an ellipsis when cut.

    Args:
        text: Any text, possibly with newlines or runs of spaces.
        limit: The most characters the line may have, the ellipsis included.

    Returns:
        The text as one line, at most ``limit`` characters long.
    """
    line = " ".join(text.split())
    return line if len(line) <= limit else line[: limit - 1] + "…"


def status_of(thread: str, board: Board, error: str | None) -> Status:
    """Say what a chat is doing, in the order the sidebar ranks it.

    Args:
        thread: The chat.
        board: The state of every squad, card, turn and subagent.
        error: The error its last turn ended with, if it ended in one.

    Returns:
        The status and a one-line reason ("" when there is none to give).
    """
    shown = [c for c in board.cards if c.shown_in == thread and not c.held]
    if shown:
        call = shown[0].call
        return NEEDS_YOU, cut_line(
            f"wants to use {call}" if call else "wants your answer"
        )
    if error:
        return ERROR, cut_line(error)
    if thread in board.busy:
        return WORKING, ""
    squad = squad_of(board.squads, thread)
    if squad is not None and squad.stopped and thread in squad.members:
        return STOPPED, ""
    for card in board.cards:
        if card.thread_key != thread:
            continue
        if card.held:
            return WAITING, "its leader decides"
        if card.shown_in != thread:
            return WAITING, f"for your answer in {short_name(card.shown_in)}"
    if thread in board.subagents:
        return WAITING, "its subagents are running"
    if authors := board.held.get(thread):
        names = ", ".join(short_name(a) for a in authors)
        return WAITING, cut_line(f"mail from {names} is waiting")
    return IDLE, ""


class SessionStatuses:
    """Pushes each chat's status when it changes, one update at a time per chat."""

    def __init__(
        self,
        read_board: Callable[[], Awaitable[Board]],
        error_of: Callable[[str], Awaitable[str | None]],
        set_error: Callable[[str, str | None], Awaitable[None]],
        emit: Callable[[dict[str, Any]], None],
    ) -> None:
        """Wire the reads and the push.

        Args:
            read_board: Gathers the board, at the moment it is called.
            error_of: The error a chat's last turn ended with, if any.
            set_error: Keeps a chat's error, or clears it with None.
            emit: Sends one frame to every page.
        """
        self._read_board = read_board
        self._error_of = error_of
        self._set_error = set_error
        self._emit = emit
        self._last: dict[str, Status] = {}
        self._locks: dict[str, asyncio.Lock] = {}
        self._pending: set[asyncio.Task[None]] = set()
        # Bumped when a chat is forgotten: an update asked for before that is dropped.
        self._forgets: defaultdict[str, int] = defaultdict(int)
        self._closed = False

    def changed(self, thread: str) -> None:
        """Re-check a chat from a sync callback; the update runs as a task."""
        self._spawn(self._refresh(thread, self._forgets[thread]))

    def squads_changed(self) -> None:
        """Re-check the chats a squad change can move, from a sync callback."""
        self._spawn(self.refresh_squads())

    def cards_changed(self) -> None:
        """Re-check the chats a card change can move, from a sync callback."""
        self._spawn(self.refresh_cards())

    def _spawn(self, update: Coroutine[Any, Any, None]) -> None:
        if self._closed:
            update.close()
            return
        task = asyncio.get_running_loop().create_task(self._logged(update))
        self._pending.add(task)
        task.add_done_callback(self._pending.discard)

    async def _logged(self, update: Coroutine[Any, Any, None]) -> None:
        try:
            await update
        except Exception:
            logger.exception("failed to update a chat's status")

    async def aclose(self) -> None:
        """Refuse new updates, and wait for the ones already started."""
        self._closed = True
        await asyncio.gather(*self._pending)

    async def turn_started(self, thread: str) -> None:
        """A turn is starting: the chat's last error goes, so it shows as working."""
        await self._set_error(thread, None)
        await self.refresh(thread)

    async def turn_stopped(self, thread: str, text: str, failed: bool) -> None:
        """A turn ended; a failed one keeps its text as the chat's error."""
        if failed:
            await self._set_error(thread, text)
            await self.refresh(thread)

    async def refresh_cards(self) -> None:
        """Re-check every chat a card can move.

        The asker, where it shows now, and where it showed before (a chat already
        pushed, which may have gone clear).
        """
        board = await self._read_board()
        shown = {c.thread_key for c in board.cards} | {c.shown_in for c in board.cards}
        for thread in {*self._last, *shown}:
            await self.refresh(thread)

    async def refresh_squads(self) -> None:
        """Re-check every chat a squad change can move, pushing what changed.

        That is each member now, and each chat already pushed: one that left its
        squad is no longer a member, but its Stopped status must still be cleared.
        """
        board = await self._read_board()
        members = {m for squad in board.squads for m in squad.members}
        for thread in {*self._last, *members}:
            await self.refresh(thread)

    async def refresh(self, thread: str) -> None:
        """Compute a chat's status now, and push it if it differs from the last."""
        await self._refresh(thread, self._forgets[thread])

    async def _refresh(self, thread: str, as_of: int) -> None:
        # Held across the reads, so an update that starts later always reads the
        # newer state and is pushed after this one.
        async with self._locks.setdefault(thread, asyncio.Lock()):
            status = status_of(
                thread, await self._read_board(), await self._error_of(thread)
            )
            # Checked after the reads, with no await before the push: a chat deleted
            # meanwhile is not pushed again.
            if as_of != self._forgets[thread] or status == self._last.get(thread):
                return
            self._last[thread] = status
            self._emit(
                {
                    "type": "session_status",
                    "thread": thread,
                    "status": status[0],
                    "reason": status[1],
                }
            )

    async def listing(self, errors: Mapping[str, str | None]) -> dict[str, Status]:
        """Compute the status of many chats from one board, pushing nothing.

        Args:
            errors: Each chat's last error, keyed by chat.

        Returns:
            Each chat's status and reason.
        """
        board = await self._read_board()
        return {t: status_of(t, board, e) for t, e in errors.items()}

    def cleared(self, thread: str) -> None:
        """Re-check a chat its transcript was cleared of, from a sync callback.

        Forgotten first: a clear wipes the error, so the page must be told the chat is
        idle even if its last push said otherwise.
        """
        self.forget(thread)
        self.changed(thread)

    def forget(self, thread: str) -> None:
        """Drop a deleted chat's status and lock; it is pushed again if it returns."""
        self._forgets[thread] += 1
        self._last.pop(thread, None)
        self._locks.pop(thread, None)
