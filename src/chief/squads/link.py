"""The squad reads the session manager and the tools need, under the lock writes share.

:class:`chief.squads.service.SquadService` changes squads; this view reads them
and guards deletes. Both hold the one lock, so a delete can't race a join.
"""

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from chief.agent.squad_link import DeleteRefusedError
from chief.persistence.squads import Squad, SquadStore
from chief.squads.roster import squad_of
from chief.squads.text import leader_choices, prompt_block


class SquadView:
    """Answers the session manager's questions about squads."""

    def __init__(self, store: SquadStore) -> None:
        """Bind to the squads.

        Args:
            store: Holds the squads.
        """
        self._store = store
        # Held across every check and its write. Never call ``manager.delete``
        # under it: that takes it again, through ``deleting``.
        self._lock = asyncio.Lock()

    async def all(self) -> list[Squad]:
        """List every squad, oldest first."""
        return await self._store.all()

    async def grouped(self) -> set[str]:
        """List every thread that leads or belongs to a squad."""
        squads = await self._store.all()
        return {thread for s in squads for thread in (s.leader, *s.members)}

    async def block(self, thread_key: str) -> str:
        """Describe a thread's squad for its system prompt.

        Args:
            thread_key: The thread whose turn is starting.

        Returns:
            The prompt section, or an empty string when it is in no squad.
        """
        squad = squad_of(await self._store.all(), thread_key)
        return prompt_block(squad, thread_key) if squad else ""

    async def is_member(self, thread_key: str) -> bool:
        """Tell whether a thread is a squad's member; its leader is not.

        Args:
            thread_key: The thread.
        """
        squad = squad_of(await self._store.all(), thread_key)
        return squad is not None and thread_key in squad.members

    @asynccontextmanager
    async def deleting(self, thread_key: str) -> AsyncIterator[None]:
        """Hold squads still while a session is deleted.

        Args:
            thread_key: The session about to go.

        Raises:
            DeleteRefusedError: If it leads a squad that still has members.
        """
        async with self._lock:
            squad = squad_of(await self._store.all(), thread_key)
            if squad and squad.leader == thread_key and squad.members:
                raise DeleteRefusedError(leader_choices(squad))
            yield
