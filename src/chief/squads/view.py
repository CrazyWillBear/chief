"""What squads mean for everyone else: who may type to, message or wipe whom.

Reads only; the one lock it takes holds squads still while a session is deleted
or a post is stored.
The dispatcher, the message router, the web page and the tools reach it through
``SessionManager.squads``.
"""

from collections.abc import AsyncIterator
from contextlib import AbstractAsyncContextManager, asynccontextmanager
from pathlib import Path

from chief.agent.squad_link import FINISHED_TEXT, STOPPED_TEXT, DeleteRefusedError
from chief.hooks.context import SquadSeat
from chief.persistence.finished import Finished
from chief.persistence.squads import Squad, SquadStore
from chief.persistence.tasks import SquadTask
from chief.squads.proxy_text import proxy_section
from chief.squads.roster import find, squad_of
from chief.squads.task_text import open_section
from chief.squads.text import (
    CHIEF,
    finished_only,
    inside_only,
    leader_choices,
    leader_only,
    prompt_block,
    wipe_refusal,
)
from chief.tools.nofollow import real_path


class SquadView:
    """Answers questions about the squads as they are stored now."""

    def __init__(
        self, store: SquadStore, lock: AbstractAsyncContextManager[set[str]]
    ) -> None:
        """Bind to the stored squads.

        Args:
            store: Holds the squads.
            lock: The lock squad changes hold; it takes the keys of those changed.
        """
        self._store = store
        self._held = lock

    @asynccontextmanager
    async def deleting(self, thread_key: str) -> AsyncIterator[None]:
        """Hold squads still while a session is deleted.

        Args:
            thread_key: The session about to go.

        Raises:
            DeleteRefusedError: If it leads a squad that still has members.
        """
        async with self._held as touched:
            squad = squad_of(await self._store.all(), thread_key)
            if squad and squad.leader == thread_key and squad.members:
                raise DeleteRefusedError(leader_choices(squad))
            if squad:
                touched.add(squad.key)
            yield

    @asynccontextmanager
    async def holding(self) -> AsyncIterator[list[Squad]]:
        """Hold squads still, handing out every squad, oldest first."""
        async with self._held:
            yield await self._store.all()

    @asynccontextmanager
    async def changing(self, squad: str) -> AsyncIterator[tuple[list[Squad], Squad]]:
        """Hold squads still while one of them is changed.

        Args:
            squad: The name of the squad about to change.

        Yields:
            Every squad, and that one.

        Raises:
            SquadError: If there is no such squad.
        """
        async with self._held as touched:
            squads = await self._store.all()
            found = find(squads, squad)
            touched.add(found.key)
            yield squads, found

    async def all(self) -> list[Squad]:
        """List every squad, oldest first."""
        return await self._store.all()

    async def grouped(self) -> set[str]:
        """List every thread that leads or belongs to a squad."""
        squads = await self._store.all()
        return {thread for s in squads for thread in (s.leader, *s.members)}

    async def is_member(self, thread_key: str) -> bool:
        """Tell whether a thread is a squad's member; its leader is not.

        Args:
            thread_key: The thread.
        """
        return thread_key in await self.leaders()

    async def leaders(self) -> dict[str, str]:
        """Map each member's thread to its leader's."""
        squads = await self._store.all()
        return {member: s.leader for s in squads for member in s.members}

    async def finished(self) -> set[str]:
        """List the temporary sessions that have finished, squad gone or not."""
        return {done.thread_key for done in await self.finished_sessions()}

    async def finished_sessions(self) -> list[Finished]:
        """List the finished sessions with their squad and time, newest first."""
        return await self._store.finished.all()

    def temporary(self, thread_key: str) -> bool:
        """Tell whether a thread was a temporary member when squads were last read.

        Args:
            thread_key: The thread.
        """
        return thread_key in self._store.temporary

    async def stop_text(self, thread_key: str) -> str | None:
        """Say why a thread takes no model call; None when it may.

        Args:
            thread_key: The thread whose turn is about to make a model call.
        """
        squad = squad_of(await self._store.all(), thread_key)
        if squad is not None:
            held = squad.stopped and thread_key != squad.leader
            return STOPPED_TEXT if held else None
        return FINISHED_TEXT if await self._store.finished.get(thread_key) else None

    async def charged_to(
        self, thread_key: str, woken_by: frozenset[str] = frozenset()
    ) -> str | None:
        """Name the squad a model call by a thread is charged to, if any.

        A member's calls always are. A leader's are only when mail from one of
        its members, from chief, or from an owner post (sender ``""``) opened the
        turn, so its ordinary chat with the owner is not charged.

        Args:
            thread_key: The thread making the call.
            woken_by: The senders of the mail that opened the turn; empty for a
                typed turn.

        Returns:
            The squad's key, or None when the call is charged to no squad.
        """
        squad = squad_of(await self._store.all(), thread_key)
        if squad is None:
            return None
        if thread_key != squad.leader:
            return squad.key
        if woken_by & {CHIEF, "", *squad.members}:
            return squad.key
        return None

    async def block(self, thread_key: str) -> str:
        """Describe a thread's squad and proxy for its system prompt.

        Args:
            thread_key: The thread whose turn is starting.

        Returns:
            The prompt sections, or an empty string when it has neither.
        """
        squad = squad_of(await self._store.all(), thread_key)
        block = ""
        if squad is not None:
            by_number = {task.number: task for task in await self.tasks(squad)}
            section = open_section(squad, thread_key, by_number)
            block = prompt_block(squad, thread_key, section)
        sections = (block, proxy_section(await self._store.proxies(), thread_key))
        return "\n\n".join(filter(None, sections))

    async def tasks(self, squad: Squad) -> list[SquadTask]:
        """List a squad's task board, by number, closed tasks included.

        Args:
            squad: The squad.
        """
        return await self._store.tasks.all(squad.id)

    async def seat(self, thread_key: str) -> SquadSeat | None:
        """Look up the squad a thread leads or belongs to, for package hooks.

        Args:
            thread_key: The thread.
        """
        squad = squad_of(await self._store.all(), thread_key)
        return SquadSeat(squad.key, squad.name, squad.leader) if squad else None

    async def worktree(self, thread_key: str) -> Path | None:
        """Find the worktree a member works in.

        Args:
            thread_key: The thread.

        Returns:
            Its folder; None for a leader, whose shell is not moved, a thread
            with none, and a folder that is gone.
        """
        squad = squad_of(await self._store.all(), thread_key)
        if squad is None or thread_key not in squad.members:
            return None
        if (made := squad.worktrees.get(thread_key)) is None:
            return None
        folder = Path(made.path)
        # Any member's shell could swap in a link that leads somewhere else.
        return folder if folder.is_dir() and real_path(folder) == folder else None

    async def view_only(self, thread_key: str) -> str | None:
        """Say why the owner can't type to a thread.

        Args:
            thread_key: The thread.

        Returns:
            The refusal, naming a member's leader to write to; None when it is
            neither a member nor finished, so the owner can.
        """
        squad = squad_of(await self._store.all(), thread_key)
        if squad is None and await self._store.finished.get(thread_key):
            return finished_only(thread_key)
        if squad is None or thread_key == squad.leader:
            return None
        return leader_only(squad, thread_key)

    async def instructs(self, caller: str, target: str) -> bool:
        """Report whether one session directs another.

        A leader directs its own members, and a proxy the sessions it speaks for.

        Args:
            caller: The session writing.
            target: The session written to.
        """
        directors = await self._store.proxies() | await self.leaders()
        return directors.get(target) == caller

    async def proxies(self) -> dict[str, str]:
        """Map each session that reaches the owner through a proxy to that proxy."""
        return await self._store.proxies()

    async def proxy_of(self, thread_key: str) -> str | None:
        """Find the session that speaks to the owner for a thread; None for none.

        Args:
            thread_key: The thread.
        """
        return (await self.proxies()).get(thread_key)

    async def reach_problem(
        self, caller: str, target: str, *, wipes: bool = False
    ) -> str | None:
        """Say why one session may not message, wake or wipe another.

        Args:
            caller: The session asking.
            target: The session it aims at.
            wipes: Whether it would erase the target's transcript, which only
                its squad's leader may do.

        Returns:
            The refusal, naming a leader or a finished session; None when it may.
        """
        finished = await self.finished()
        # The caller too: what it does after finishing must reach no one.
        if gone := next((key for key in (target, caller) if key in finished), None):
            return finished_only(gone)
        if caller == target:
            return None
        squads = await self._store.all()
        ours, theirs = squad_of(squads, caller), squad_of(squads, target)
        leads = ours is not None and caller == ours.leader
        if ours and not leads and theirs != ours:
            return inside_only(ours)
        if theirs is None or (leads and theirs == ours):
            return None
        if wipes:
            return wipe_refusal(theirs, target)
        if ours or target == theirs.leader:
            return None
        return leader_only(theirs, target)
