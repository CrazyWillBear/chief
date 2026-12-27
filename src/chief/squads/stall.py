"""The stall reminder: a squad whose open tasks stopped moving tells its leader, once.

A squad is stalled when a turn ends, a task is still open, and nothing in the squad
is running, has mail waiting, has subagents, or waits on an owner card. The leader
is told once; the next reminder waits for a change to the board.
"""

import asyncio
from collections.abc import Callable, Sequence
from dataclasses import replace

from chief.adapters.base import SYSTEM
from chief.agent.manager import SessionManager
from chief.approvals import ApprovalBroker
from chief.persistence.models import PeerMessageRow
from chief.persistence.tasks import TaskStore
from chief.squads.board import Messenger
from chief.squads.roster import squad_of
from chief.squads.task_mail import board_row
from chief.squads.task_text import stall_text
from chief.squads.text import CHIEF
from chief.squads.view import SquadView


class StallReminder:
    """Tells a squad's leader, once, that its open tasks have stopped moving."""

    def __init__(
        self,
        squads: SquadView,
        store: TaskStore,
        messenger: Messenger,
        manager: SessionManager,
        approvals: ApprovalBroker,
        has_subagents: Callable[[str], bool],
    ) -> None:
        """Bind the reminder to the squads, their tasks and the live sessions.

        Args:
            squads: Says which squad a thread is in; its lock holds each check.
            store: Holds the tasks, which record that the leader was reminded.
            messenger: Wakes the leader with the reminder.
            manager: Says which sessions are running or have mail waiting.
            approvals: Lists the owner cards a squad session may be waiting on.
            has_subagents: Says whether a thread has subagents running.
        """
        self._squads = squads
        self._store = store
        self._messenger = messenger
        self._manager = manager
        self._approvals = approvals
        self._has_subagents = has_subagents
        # Threads whose turn has ended and whose check is still running. Their
        # session still holds its lock until the check returns, so they count as idle.
        self._finishing: set[str] = set()

    async def turn_ended(self, thread_key: str) -> None:
        """Check the squad a thread belongs to, now that its turn has ended.

        Args:
            thread_key: The thread whose turn ended.
        """
        task = asyncio.current_task()
        # Shutting down: the turn is replayed, and its end is checked then.
        if task is not None and task.cancelling():
            return
        self._finishing.add(thread_key)
        try:
            if await self._squads.seat(thread_key) is None:
                return
            if notice := await self._remind(thread_key):
                await self._messenger.announce(CHIEF, notice.id, [notice.recipient])
        finally:
            self._finishing.discard(thread_key)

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
        """Whether nothing in the squad is running, waiting or parked on the owner.

        A thread whose turn is being checked is not running, though its lock is
        still held until the check returns. Overlapping checks each count the
        other as finished, so the last one sends; the reminded flag keeps it to one.
        """
        waiting = {
            card.thread_key for card in self._approvals.open_cards() if not card.held
        }
        for key in keys:
            if key not in self._finishing and self._running(key):
                return False
            if key in waiting or self._has_subagents(key):
                return False
            if await self._manager.has_unread_mail(key):
                return False
        return True

    def _running(self, key: str) -> bool:
        """Whether a thread's session has a turn in flight."""
        session = self._manager.peek(key)
        return session is not None and session.busy
