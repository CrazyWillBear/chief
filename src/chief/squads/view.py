"""What squads mean for everyone else: who may type to, message or wipe whom.

Reads only; the one lock it takes holds squads still while a session is deleted
or a post is stored.
The dispatcher, the message router, the web page and the tools reach it through
``SessionManager.squads``.
"""

from collections.abc import AsyncIterator
from contextlib import AbstractAsyncContextManager, asynccontextmanager

from chief.agent.squad_link import DeleteRefusedError
from chief.hooks.context import SquadSeat
from chief.persistence.squads import Squad, SquadStore
from chief.squads.roster import squad_of
from chief.squads.text import (
    CHIEF_SENDER,
    inside_only,
    leader_choices,
    leader_only,
    prompt_block,
    wipe_refusal,
)


class SquadView:
    """Answers questions about the squads as they are stored now."""

    def __init__(
        self, store: SquadStore, lock: AbstractAsyncContextManager[None]
    ) -> None:
        """Bind to the stored squads.

        Args:
            store: Holds the squads.
            lock: The lock squad changes hold.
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
        async with self._held:
            squad = squad_of(await self._store.all(), thread_key)
            if squad and squad.leader == thread_key and squad.members:
                raise DeleteRefusedError(leader_choices(squad))
            yield

    @asynccontextmanager
    async def holding(self) -> AsyncIterator[list[Squad]]:
        """Hold squads still, handing out every squad, oldest first."""
        async with self._held:
            yield await self._store.all()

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

    async def stopped(self, thread_key: str) -> bool:
        """Whether a thread is held by a stopped squad: a member, not its leader.

        Args:
            thread_key: The thread whose turn is about to make a model call.
        """
        squad = squad_of(await self._store.all(), thread_key)
        return squad is not None and squad.stopped and thread_key != squad.leader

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
        if woken_by & {CHIEF_SENDER, "", *squad.members}:
            return squad.key
        return None

    async def block(self, thread_key: str) -> str:
        """Describe a thread's squad for its system prompt.

        Args:
            thread_key: The thread whose turn is starting.

        Returns:
            The prompt section, or an empty string when it is in no squad.
        """
        squad = squad_of(await self._store.all(), thread_key)
        return prompt_block(squad, thread_key) if squad else ""

    async def seat(self, thread_key: str) -> SquadSeat | None:
        """Look up the squad a thread leads or belongs to, for package hooks.

        Args:
            thread_key: The thread.
        """
        squad = squad_of(await self._store.all(), thread_key)
        return SquadSeat(squad.key, squad.name, squad.leader) if squad else None

    async def view_only(self, thread_key: str) -> str | None:
        """Say why the owner can't type to a thread.

        Args:
            thread_key: The thread.

        Returns:
            The refusal, naming the leader to write to; None when it is no
            member, so the owner can.
        """
        squad = squad_of(await self._store.all(), thread_key)
        if squad is None or thread_key == squad.leader:
            return None
        return leader_only(squad, thread_key)

    async def instructs(self, caller: str, target: str) -> bool:
        """Report whether one session directs another: a leader, its own member.

        Args:
            caller: The session writing.
            target: The session written to.
        """
        return (await self.leaders()).get(target) == caller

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
            The refusal, naming a leader; None when it may.
        """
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
