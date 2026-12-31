"""Limit how often a squad member whose chat has others in it wakes its leader.

Each such member may wake its leader ``per_hour`` times in an hour; the wakes past
that wait. Mail that waits stays an ordinary unread row, read at the leader's next
wake. A timer releases it once the oldest wake is an hour old, as one wake that reads
all of it. The counts live in memory, so a restart resets them, and at boot unread
mail wakes the leader as it always does. Whether mail waits is computed from the mail
itself: unread, from a limited member, and that member at its limit now.
"""

import time
from collections import defaultdict, deque
from collections.abc import Callable

from chief.agent.manager import SessionManager
from chief.periodic import Periodic
from chief.persistence.models import PeerMessageRow, mail_author
from chief.persistence.store import MessageStore

HOUR_S = 3600.0
TICK_S = 60.0


class WakeLimit(Periodic):
    """The wakes each member has made in the last hour, and the timer that releases."""

    def __init__(
        self,
        store: MessageStore,
        manager: SessionManager,
        per_hour: int,
        wake: Callable[[str, str, str], None],
        paused: Callable[[str, str], bool],
        clock: Callable[[], float] = time.time,
    ) -> None:
        """Set up the limit; nothing runs until :meth:`start`.

        Args:
            store: Reads the unread mail and each thread's channel.
            manager: Says which threads are busy, and answers the squad questions.
            per_hour: The wakes each member may make in an hour.
            wake: Tells a receiver's channel, thread and mail id (the router's tell).
            paused: Tells whether two threads are paused with each other.
            clock: Epoch seconds now; a test moves it.
        """
        super().__init__(TICK_S)
        self._store = store
        self._manager = manager
        self._per_hour = per_hour
        self._wake = wake
        self._paused = paused
        self._clock = clock
        self._times: defaultdict[str, deque[float]] = defaultdict(deque)
        # (reader, member) pairs whose wake was refused and not yet released.
        self._refused: set[tuple[str, str]] = set()
        # (reader, member) pairs with an admitted wake that has not started yet.
        self._queued: set[tuple[str, str]] = set()
        self._on_held: Callable[[str], None] = lambda _reader: None

    def set_on_held(self, callback: Callable[[str], None]) -> None:
        """Call ``callback`` with a reader whenever a wake of its leader is refused."""
        self._on_held = callback

    def admit(self, member: str, reader: str) -> bool:
        """Count a wake of ``reader`` by ``member``'s mail, or refuse it.

        A wake already queued for the same pair is admitted without a second count:
        the turn it started reads all the mail unread when it runs.

        Args:
            member: The member whose mail would wake the reader.
            reader: The leader's thread.

        Returns:
            True when the reader may be woken now.
        """
        key = (reader, member)
        if key in self._queued:
            return True
        if self._full(member):
            self._refused.add(key)
            self._on_held(reader)
            return False
        self._times[member].append(self._clock())
        self._queued.add(key)
        return True

    def started(self, reader: str, member: str) -> None:
        """Note that a queued wake has begun; mail arriving from now counts afresh."""
        self._queued.discard((reader, member))

    async def waiting(self) -> dict[str, list[str]]:
        """Say whose mail waits for each leader: unread, from a member at its limit.

        Returns:
            Each reader's thread key to the sorted members whose mail waits for it.
        """
        held: dict[str, list[str]] = {}
        for reader, _channel in await self._store.unread_threads():
            authors = {
                mail_author(row.sender)
                for row in await self._limited_mail(reader)
                if self._full(mail_author(row.sender))
            }
            if authors:
                held[reader] = sorted(authors)
        return held

    async def tick(self) -> None:
        """Release the refused mail of each member whose oldest wake is an hour old.

        One wake per leader: its turn reads all the mail that waits for it.
        """
        busy = self._manager.busy_threads()
        woken: set[str] = set()
        for reader, member in sorted(self._refused):
            if self._full(member) or self._paused(member, reader) or reader in busy:
                continue
            mine = [
                row
                for row in await self._limited_mail(reader)
                if mail_author(row.sender) == member
            ]
            channel = await self._store.channel(reader)
            # Dropped only once read: a failed read leaves the pair for the next tick.
            self._refused.discard((reader, member))
            if not mine or channel is None or reader in woken:
                continue
            woken.add(reader)
            self._times[member].append(self._clock())
            self._wake(channel, reader, mine[-1].id)

    def _recent(self, member: str) -> deque[float]:
        times = self._times[member]
        while times and times[0] <= self._clock() - HOUR_S:
            times.popleft()
        return times

    def _full(self, member: str) -> bool:
        return len(self._recent(member)) >= self._per_hour

    async def _limited_mail(self, reader: str) -> list[PeerMessageRow]:
        """The unread mail to a reader that a limited member sent, oldest first."""
        rows: list[PeerMessageRow] = []
        for row in await self._store.unread_mail(reader):
            if row.wake is False:  # a note starts no turn, so it never waits
                continue
            if await self._manager.squads.limits_wake(row.sender, reader):
                rows.append(row)
        return rows
