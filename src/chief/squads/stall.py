"""The stall reminder: a squad whose open tasks stopped moving tells its leader, once.

A squad is stalled when a turn ends, a task is still open, and nothing in the squad
is running, has a stop still being handled, has mail waiting, has subagents, or
waits on an owner card or on the outcome of the call it approved. The leader is told
once; the next reminder waits for a change to the board.
"""

from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager
from dataclasses import replace

from chief.adapters.base import SYSTEM
from chief.agent.manager import SessionManager
from chief.approvals import Card
from chief.peers.envelope import CHIEF
from chief.persistence.models import PeerMessageRow
from chief.persistence.tasks import TaskStore
from chief.squads.board import Messenger
from chief.squads.roster import squad_of
from chief.squads.task_mail import board_row
from chief.squads.task_text import stall_text
from chief.squads.view import SquadView


def busy(
    manager: SessionManager,
    has_subagents: Callable[[str], bool],
    cards: Callable[[str], Sequence[Card]],
    thread_key: str,
    *,
    held: bool,
) -> bool:
    """Whether a thread is in a turn, or waits on its subagents or on a card.

    Args:
        manager: Says whether the thread's turn is running or ending.
        has_subagents: Says whether the thread has subagents running.
        cards: Lists the thread's open cards.
        thread_key: The thread asked about.
        held: Whether a held card counts too. A held card is one the leader was
            told of and must act on, so the stall reminder leaves it out, but a
            member waiting on one is not finished.
    """
    return (
        manager.in_turn(thread_key)
        or has_subagents(thread_key)
        or any(held or not card.held for card in cards(thread_key))
    )


class StallReminder:
    """Tells a squad's leader, once, that its open tasks have stopped moving."""

    def __init__(
        self,
        squads: SquadView,
        store: TaskStore,
        messenger: Messenger,
        manager: SessionManager,
        cards: Callable[[str], Sequence[Card]],
        has_subagents: Callable[[str], bool],
    ) -> None:
        """Bind the reminder to the squads, their tasks and the live sessions.

        Args:
            squads: Says which squad a thread is in; its lock holds each check.
            store: Holds the tasks, which record that the leader was reminded.
            messenger: Wakes the leader with the reminder.
            manager: Says which sessions are running or have mail waiting.
            cards: Lists a thread's cards that are open or whose call has no outcome.
            has_subagents: Says whether a thread has subagents running.
        """
        self._squads = squads
        self._store = store
        self._messenger = messenger
        self._manager = manager
        self._cards = cards
        self._has_subagents = has_subagents
        # Threads whose stop is still being handled: their notice may not be saved yet.
        # A list, as a thread's next turn can stop before the last stop is handled.
        self._stopping: list[str] = []

    @contextmanager
    def stopping(self, thread_key: str) -> Iterator[None]:
        """Count a thread as busy while its stop is handled, however that ends.

        Args:
            thread_key: The thread whose turn just stopped.
        """
        self._stopping.append(thread_key)
        try:
            yield
        finally:
            self._stopping.remove(thread_key)

    async def turn_ended(self, thread_key: str) -> None:
        """Check the squad a thread belongs to, now that its turn has ended.

        Args:
            thread_key: The thread whose turn ended.
        """
        if await self._squads.seat(thread_key) is None:
            return
        if notice := await self._remind(thread_key):
            await self._messenger.announce(CHIEF, notice.id, [notice.recipient])

    async def _remind(self, thread_key: str) -> PeerMessageRow | None:
        """Save the reminder if the squad is stalled.

        Returns:
            The reminder to announce, or None when the squad is not stalled.
        """
        async with self._squads.holding() as squads:
            squad = squad_of(squads, thread_key)
            if squad is None or squad.stopped:
                return None
            tasks = {task.number: task for task in await self._store.all(squad.id)}
            open_tasks = [task for task in tasks.values() if task.open]
            if not open_tasks or any(task.reminded for task in tasks.values()):
                return None
            if not await self._idle([squad.leader, *squad.members]):
                return None
            text = stall_text(open_tasks, tasks)
            notice = board_row(CHIEF, squad.leader, text, SYSTEM)
            marked = [replace(task, reminded=True) for task in tasks.values()]
            await self._store.save(squad.id, marked, [notice])
            return notice

    async def _idle(self, keys: Sequence[str]) -> bool:
        """Whether nothing in the squad is running, waiting or parked on the owner."""
        # Looked at on both sides of the mail reads: a stop that ends during them has
        # just sent mail, and a turn that starts during them has just taken some.
        if self._any_at_work(keys):
            return False
        for key in keys:
            if await self._manager.has_unread_mail(key):
                return False
        return not self._any_at_work(keys)

    def _any_at_work(self, keys: Sequence[str]) -> bool:
        """Whether a thread is running, stopping, or waits on subagents or a card."""
        return any(
            key in self._stopping
            or busy(self._manager, self._has_subagents, self._cards, key, held=False)
            for key in keys
        )
