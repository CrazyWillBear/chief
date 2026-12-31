"""Limit how often a squad member whose chat has others in it wakes its leader.

Each such member may wake its leader ``per_hour`` times in an hour; the wakes past
that wait. Mail for a running turn counts too, as it keeps that turn going. Mail that
waits stays an ordinary unread row, read at the leader's next wake. A timer releases
it once the oldest wake is an hour old, or its sender is no longer limited, as one
wake that reads all of it. The counts live in memory, so a restart resets them, and at
boot unread mail wakes the leader as it always does. Whether mail waits is computed from
the mail itself: unread, from a limited member, and that member at its limit now.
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
        wake: Callable[[str, str, str, str | None], None],
        paused: Callable[[str, str], bool],
        clock: Callable[[], float] = time.time,
    ) -> None:
        """Set up the limit; nothing runs until :meth:`start`.

        Args:
            store: Reads the unread mail and each thread's channel.
            manager: Says which threads are busy, and answers the squad questions.
            per_hour: The wakes each member may make in an hour.
            wake: Tells a receiver's channel, thread and mail id, and the member
                whose limit it counts against, if any (the router's tell).
            paused: Tells whether two threads are paused with each other.
            clock: Epoch seconds now; a test moves it.
        """
        super().__init__(TICK_S)
        self._store = store
        self._manager = manager
        self.set_per_hour(per_hour)
        self._wake = wake
        self._paused = paused
        self._clock = clock
        self._times: defaultdict[str, deque[float]] = defaultdict(deque)
        # (reader, member) pairs whose wake was refused and not yet released.
        self._refused: set[tuple[str, str]] = set()
        # (reader, member) pairs with admitted mail that no turn has read yet.
        self._queued: set[tuple[str, str]] = set()
        self._on_held: Callable[[str], None] = lambda _reader: None

    def set_per_hour(self, per_hour: int) -> None:
        """Change the wakes each member may make in an hour; those made still count.

        Args:
            per_hour: The wakes.
        """
        self._per_hour = per_hour

    def set_on_held(self, callback: Callable[[str], None]) -> None:
        """Call ``callback`` with a reader whenever a wake of its leader is refused."""
        self._on_held = callback

    def admit(self, member: str, reader: str) -> bool:
        """Count a wake of ``reader`` by ``member``'s mail, or refuse it.

        While admitted mail of the same pair is unread, more is admitted without a
        second count: one turn reads all of it.

        Args:
            member: The member whose mail would wake the reader.
            reader: The leader's thread.

        Returns:
            True when the mail may wake the reader, or keep its running turn going.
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

    def drained(self, reader: str) -> None:
        """Note that a reader's turn has read its mail; what arrives now counts afresh.

        Args:
            reader: The leader's thread.
        """
        self._queued = {key for key in self._queued if key[0] != reader}

    def ended(self, reader: str, member: str) -> None:
        """Note that an admitted wake is over, though it may have read nothing.

        Args:
            reader: The leader's thread.
            member: The member whose mail it was for.
        """
        self._queued.discard((reader, member))

    async def waiting(self) -> dict[str, list[str]]:
        """Say whose mail waits for each leader: unread, from a member at its limit.

        Returns:
            Each reader's thread key to the sorted members whose mail waits for it.
        """
        # Read on every status update, so nothing is asked while no one is at a limit.
        if not any(self._full(member) for member in self._times):
            return {}
        held: dict[str, list[str]] = {}
        for reader, _channel in await self._store.unread_threads():
            senders = {row.sender for row in await self._unread(reader)}
            authors = {
                mail_author(sender)
                for sender in senders
                if self._full(mail_author(sender))
                and await self._manager.squads.limits_wake(sender, reader)
            }
            if authors:
                held[reader] = sorted(authors)
        return held

    async def tick(self) -> None:
        """Release the refused mail of each member that may wake its reader again.

        That is once its oldest wake is an hour old, or at once when it is no longer
        limited there: it left the squad, or the squad has another leader or is gone.
        One wake per reader: its turn reads all the mail that waits for it.
        """
        busy = self._manager.busy_threads()
        woken: set[str] = set()
        for reader, member in sorted(self._refused):
            if self._paused(member, reader) or reader in busy:
                continue
            limited = await self._manager.squads.limits_wake(member, reader)
            if limited and self._full(member):
                continue
            mine = [
                row
                for row in await self._unread(reader)
                if mail_author(row.sender) == member
            ]
            channel = await self._store.channel(reader)
            # Dropped only once read: a failed read leaves the pair for the next tick.
            self._refused.discard((reader, member))
            if not mine or channel is None or reader in woken:
                continue
            woken.add(reader)
            self._wake(channel, reader, mine[-1].id, member if limited else None)

    def _full(self, member: str) -> bool:
        times = self._times.get(member, deque())
        while times and times[0] <= self._clock() - HOUR_S:
            times.popleft()
        return len(times) >= self._per_hour

    async def _unread(self, reader: str) -> list[PeerMessageRow]:
        """The unread mail that is to wake a reader, oldest first: no notes."""
        return [r for r in await self._store.unread_mail(reader) if r.wake is not False]
