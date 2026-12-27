"""The task board's writes: a change to a squad's tasks, saved with the mail it causes.

The rules that decide a change live in ``chief.squads.task_rules`` and its wording
in ``chief.squads.task_text``. A change is saved in one commit with the mail it
causes, and only then are the sessions it wakes told. The sweep drops assignees
who have left their squad.
"""

import logging
from collections.abc import Mapping, Sequence
from dataclasses import replace

from chief.adapters.base import PEER, SYSTEM
from chief.peers.envelope import PeerMessage, mail_row, new_id, render, session_label
from chief.persistence.models import PeerMessageRow
from chief.persistence.squads import Squad
from chief.persistence.tasks import SquadTask, TaskStore
from chief.squads.board import Messenger
from chief.squads.roster import find, squad_for
from chief.squads.task_rules import TaskChange, changed, listed, live
from chief.squads.task_text import (
    go_text,
    outcome,
    results_text,
    task_detail,
    task_line,
)
from chief.squads.text import CHIEF, SquadError, short_name
from chief.squads.view import SquadView

logger = logging.getLogger(__name__)


class TaskBoard:
    """Changes to the squads' task boards, and reading them back."""

    def __init__(
        self, squads: SquadView, store: TaskStore, messenger: Messenger
    ) -> None:
        """Bind the board to the squads, its rows and the sessions it wakes.

        Args:
            squads: Says who is in which squad; its lock holds each change.
            store: Holds the tasks.
            messenger: Labels a session's words and wakes sessions.
        """
        self._squads = squads
        self._store = store
        self._messenger = messenger

    async def create(
        self, actor: str | None, change: TaskChange, squad_name: str = ""
    ) -> str:
        """Create a task on a squad's board.

        Args:
            actor: The thread key acting, or None for the owner.
            change: The new task: a name, and optionally the rest.
            squad_name: The squad, for the owner; a session's own is used otherwise.

        Returns:
            What was created and what happens next.

        Raises:
            SquadError: If the change is refused.
        """
        return await self._change(actor, None, change, squad_name)

    async def update(
        self,
        actor: str | None,
        number: int,
        change: TaskChange,
        squad_name: str = "",
    ) -> str:
        """Change a task on a squad's board.

        Args:
            actor: The thread key acting, or None for the owner.
            number: The task to change.
            change: What to change; a field left None stays as it is.
            squad_name: The squad, for the owner; a session's own is used otherwise.

        Returns:
            What changed and what happens next.

        Raises:
            SquadError: If the change is refused.
        """
        return await self._change(actor, number, change, squad_name)

    async def listing(
        self, actor: str | None, number: int | None = None, squad_name: str = ""
    ) -> str:
        """Read a squad's board, or one task on it.

        Args:
            actor: The thread key reading, or None for the owner.
            number: The task to read, or None for every task.
            squad_name: The squad, for the owner; a session's own is used otherwise.

        Returns:
            One line per task, or the one task with its description.

        Raises:
            SquadError: If the squad or the task is not there.
        """
        squad = _squad(await self._squads.all(), actor, squad_name)
        tasks = {task.number: task for task in await self._store.all(squad.id)}
        if number is None:
            lines = [task_line(task, tasks) for task in tasks.values()]
            return "\n".join(lines) or "no tasks"
        if number not in tasks:
            raise SquadError(f"there is no task #{number}")
        return task_detail(tasks[number], tasks)

    async def sweep(self) -> None:
        """Drop assignees who have left their squad, and tell each leader who.

        Runs after every squad change, so a departure heals even when its own
        sweep was lost. A failure is logged, not raised: the membership change
        is already saved, and it must not fail the change that caused it.
        """
        try:
            if not await self._any_gone():
                return
            notices: list[PeerMessageRow] = []
            async with self._squads.holding() as squads:
                for squad in squads:
                    if notice := await self._unassign(squad):
                        notices.append(notice)
            for notice in notices:
                await self._messenger.announce(CHIEF, notice.id, [notice.recipient])
        except Exception:
            logger.exception("could not unassign the squad members who left")

    async def _change(
        self,
        actor: str | None,
        number: int | None,
        change: TaskChange,
        squad_name: str,
    ) -> str:
        # Held until the change is saved, so no squad can go or change leader meanwhile.
        async with self._squads.holding() as squads:
            squad = _squad(squads, actor, squad_name)
            before = {task.number: task for task in await self._store.all(squad.id)}
            after = changed(squad, before, number, change, actor)
            if after == before:
                return "nothing changed."
            target = max(after) if number is None else number
            # Judged as the members see the board: an assignee who has left is
            # neither woken nor named here, and the sweep below drops them.
            seen_before = _members_only(squad, before)
            seen_after = _members_only(squad, after)
            stored, wakes = await self._mail(
                squad, actor, seen_before, seen_after, target, change
            )
            await self._store.save(
                squad.id, [replace(t, reminded=False) for t in after.values()], stored
            )
        # Woken only once the change is saved, so a woken session reads it.
        warning = None
        for row in wakes:
            warning = (
                await self._messenger.announce(row.sender, row.id, [row.recipient])
                or warning
            )
        reply = outcome(seen_before, seen_after, target)
        return f"{reply}\n{warning}" if warning and actor is not None else reply

    async def _mail(
        self,
        squad: Squad,
        actor: str | None,
        before: Mapping[int, SquadTask],
        after: Mapping[int, SquadTask],
        target: int,
        change: TaskChange,
    ) -> tuple[list[PeerMessageRow], list[PeerMessageRow]]:
        """The mail a change causes: every row to store, and the rows that wake."""
        stored: list[PeerMessageRow] = []
        wakes: list[PeerMessageRow] = []
        for task, key in _woken(before, after):
            if results := results_text(task, after):
                stored.append(board_row(CHIEF, key, results, PEER))
            label = await self._messenger.label(squad.leader, key)
            go = board_row(squad.leader, key, go_text(task), label)
            stored.append(go)
            wakes.append(go)
        if note := await self._note(squad, actor, before, after, target, change):
            stored.append(note)
            wakes.append(note)
        return stored, wakes

    async def _note(
        self,
        squad: Squad,
        actor: str | None,
        before: Mapping[int, SquadTask],
        after: Mapping[int, SquadTask],
        target: int,
        change: TaskChange,
    ) -> PeerMessageRow | None:
        """The one message to the leader that a change makes, if any."""
        if actor == squad.leader:
            return None
        if actor is None:
            lines = [
                "The owner changed the task board:",
                outcome(before, after, target),
            ]
            if change.result:
                lines.append(f"Result: {change.result}")
            return board_row(CHIEF, squad.leader, "\n".join(lines), SYSTEM)
        if after[target].status != "done":
            return None
        label = await self._messenger.label(actor, squad.leader)
        text = "\n".join([outcome(before, after, target), f"Result: {change.result}"])
        return board_row(actor, squad.leader, text, label)

    async def _any_gone(self) -> bool:
        """Whether any open task is assigned to someone no longer in its squad."""
        for squad in await self._squads.all():
            for task in await self._store.all(squad.id):
                if _gone(squad, task):
                    return True
        return False

    async def _unassign(self, squad: Squad) -> PeerMessageRow | None:
        """Drop a squad's departed assignees, saved with the leader's notice.

        Returns:
            The notice to the leader, or None when no one has left.
        """
        dropped: list[SquadTask] = []
        left: dict[str, list[int]] = {}
        for task in await self._store.all(squad.id):
            gone = _gone(squad, task)
            if not gone:
                continue
            for key in gone:
                left.setdefault(key, []).append(task.number)
            kept = tuple(key for key in task.assignees if key in squad.members)
            status = task.status
            if status == "in_progress" and not kept:
                status = "todo"
            dropped.append(replace(task, assignees=kept, status=status))
        if not dropped:
            return None
        lines = [
            f"{short_name(key)} left the squad, so they're unassigned from "
            f"{listed(numbers)}."
            for key, numbers in left.items()
        ]
        notice = board_row(CHIEF, squad.leader, "\n".join(lines), SYSTEM)
        await self._store.save(squad.id, dropped, [notice])
        return notice


def _squad(squads: Sequence[Squad], actor: str | None, squad_name: str) -> Squad:
    """The squad a change is for: a session's own, or the one the owner names."""
    return find(squads, squad_name) if actor is None else squad_for(squads, actor)


def _woken(
    before: Mapping[int, SquadTask], after: Mapping[int, SquadTask]
) -> list[tuple[SquadTask, str]]:
    """Each task and assignee a change makes live: the pairs to wake."""
    pairs: list[tuple[SquadTask, str]] = []
    for number, task in sorted(after.items()):
        prev = before.get(number)
        fresh = live(task) - (live(prev) if prev is not None else set())
        pairs += [(task, key) for key in sorted(fresh)]
    return pairs


def _gone(squad: Squad, task: SquadTask) -> list[str]:
    """The assignees of an open task who are no longer in its squad."""
    if not task.open:
        return []
    return [key for key in task.assignees if key not in squad.members]


def _members_only(squad: Squad, board: Mapping[int, SquadTask]) -> dict[int, SquadTask]:
    """The board with departed assignees dropped from every task."""
    return {
        number: replace(
            task,
            assignees=tuple(key for key in task.assignees if key in squad.members),
        )
        for number, task in board.items()
    }


def board_row(sender: str, to: str, text: str, label: str) -> PeerMessageRow:
    """Build a stored message from a task change, as its receiver will read it."""
    message = PeerMessage(new_id(), sender, to, text)
    source = sender if sender == CHIEF else session_label(sender)
    rendered = render(message, source, untrusted=label == SYSTEM)
    return mail_row(message, rendered, label)
