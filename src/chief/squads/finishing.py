"""Finishing: a temporary member hands over its result and leaves for good.

The result, the ends of its tasks and its departure are one commit, so a death
leaves either a member still at work or a finished session with its result saved.
The session is not deleted here: it is mid-turn, and its transcript is still being
written. ``chief.squads.cleanup`` deletes it later.
"""

import logging
import time
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import replace

from chief.approvals import Card
from chief.peers.trust import as_result
from chief.persistence.models import PeerMessageRow
from chief.persistence.squads import Squad, SquadStore
from chief.persistence.tasks import SquadTask, TaskNote
from chief.squads.board import Messenger
from chief.squads.notices import card_items
from chief.squads.roster import squad_of
from chief.squads.task_mail import board_row, go_mail
from chief.squads.task_notes import RESULT_CHARS, finished
from chief.squads.task_rules import members_only, settle
from chief.squads.task_text import branches_of, outcome
from chief.squads.text import SquadError, short_name
from chief.squads.view import SquadView

logger = logging.getLogger(__name__)

# Cancels a finished session's subagents and deletes what would wake it.
Tidy = Callable[[str], Awaitable[None]]


class Finishing:
    """Ends temporary sessions at their own request."""

    def __init__(
        self,
        squads: SquadView,
        store: SquadStore,
        messenger: Messenger,
        cards: Callable[[str], Sequence[Card]],
        unread: Callable[[str], Awaitable[bool]],
        tidy: Tidy,
        clock: Callable[[], float] = time.time,
    ) -> None:
        """Wire the finish to what it reads and ends.

        Args:
            squads: Its lock holds the squad still during a finish.
            store: Saves each finish.
            messenger: Labels a session's words and wakes sessions.
            cards: Lists a session's cards that have no outcome yet.
            unread: Tells whether a session has mail it has not read.
            tidy: Ends what the session leaves running; repeated by the cleanup.
            clock: Tells the time in epoch seconds.
        """
        self._squads = squads
        self._store = store
        self._messenger = messenger
        self._cards = cards
        self._unread = unread
        self._tidy = tidy
        self._clock = clock

    async def finish(self, thread_key: str, result: str) -> str:
        """End a temporary session's job and send its result to the leader.

        Args:
            thread_key: The session, which must be a temporary member.
            result: What it hands over.

        Returns:
            Confirmation; the session makes no model call after it.

        Raises:
            SquadError: If it may not finish, or not yet; nothing changes then.
        """
        if not result.strip():
            raise SquadError("finish needs a result for the leader")
        squad = _temporary_in(await self._store.all(), thread_key)
        async with self._squads.changing(squad.name) as (squads, _):
            squad = _temporary_in(squads, thread_key)
            if items := card_items(self._cards(thread_key)):
                raise SquadError(
                    f"can't finish yet: {'; '.join(items)}. End your turn; you are "
                    "woken with the outcome, and can finish then"
                )
            tasks, stored, wakes = await self._closing(squad, thread_key, result)
            # Last, so little can still arrive: once finished, no turn acts on it.
            if await self._unread(thread_key):
                raise SquadError(
                    "can't finish yet: you have unread messages, which follow this. "
                    "Act on them, then call finish again"
                )
            await self._store.finished.finish(
                squad, thread_key, self._clock(), tasks, stored
            )
            # Inside, as leaving syncs the worktrees: git may take minutes, and must
            # find no subagent still at work in the one it removes.
            await self._follow_up(thread_key, wakes)
        return f"finished; your result is with {short_name(squad.leader)}"

    async def _follow_up(self, thread_key: str, wakes: list[PeerMessageRow]) -> None:
        """Wake those with new mail and end what the session left running."""
        try:
            for row in wakes:
                await self._messenger.announce(row.sender, row.id, [row.recipient])
            await self._tidy(thread_key)
        except Exception:
            # The finish is saved and can't be undone. The cleanup tidies again, and
            # unread mail is read at its receiver's next turn or the next boot.
            logger.exception("could not follow up on finished %s", thread_key)

    async def _closing(
        self, squad: Squad, thread_key: str, result: str
    ) -> tuple[list[SquadTask], list[PeerMessageRow], list[PeerMessageRow]]:
        """The board once its tasks are done, the mail to store, and what wakes."""
        before = {task.number: task for task in await self._squads.tasks(squad)}
        mine = [t for t in before.values() if t.open and thread_key in t.assignees]
        note = TaskNote(thread_key, self._clock(), result[:RESULT_CHARS])
        done = {
            task.number: replace(
                finished(task, note), branches=branches_of(task, squad.worktrees)
            )
            for task in mine
        }
        after = settle({**before, **done})
        seen_before, seen_after = (
            members_only(squad, before),
            members_only(squad, after),
        )
        stored, wakes = await go_mail(self._messenger, squad, seen_before, seen_after)
        last = " It was the last member, so the squad is deleted."
        lines = [
            f"Temporary session {short_name(thread_key)} finished its job and left "
            f"squad {squad.name}.{last if len(squad.members) == 1 else ''}",
            *(outcome(seen_before, seen_after, number) for number in done),
            f"Its result:\n{result}",
        ]
        label = as_result(await self._messenger.label(thread_key, squad.leader))
        report = board_row(thread_key, squad.leader, "\n".join(lines), label, squad.key)
        if done:  # the board changed, so a later stall is worth a new reminder
            after = {n: replace(task, reminded=False) for n, task in after.items()}
        return list(after.values()), [*stored, report], [*wakes, report]


def _temporary_in(squads: Sequence[Squad], thread_key: str) -> Squad:
    """The squad a temporary member is in; any other session is refused."""
    squad = squad_of(squads, thread_key)
    if squad is None or thread_key not in squad.temporary:
        raise SquadError("only a temporary squad session can finish")
    return squad
