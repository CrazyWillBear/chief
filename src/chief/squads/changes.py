"""The lock squad changes hold, and what holds squads still under it."""

import asyncio
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping, Sequence
from contextlib import AbstractAsyncContextManager, asynccontextmanager
from types import TracebackType

from chief.agent.squad_link import DeleteRefusedError
from chief.persistence.squads import Squad, SquadStore
from chief.squads.roster import find, squad_of
from chief.squads.text import SquadError, leader_choices


class ChangeLock:
    """Runs squad changes one at a time and announces each once it is over."""

    def __init__(self, on_change: Callable[[set[str]], Awaitable[None]]) -> None:
        """Create the lock, unheld.

        Args:
            on_change: Called after each holder that finished without an error,
                with the lock free again and the keys that holder named.
        """
        self._lock = asyncio.Lock()
        self._on_change = on_change
        self._touched: set[str] = set()

    async def __aenter__(self) -> set[str]:
        """Wait for the change before this one.

        Returns:
            An empty set, for the ``Squad.key`` of each squad the holder changes.
        """
        await self._lock.acquire()
        self._touched = set()
        return self._touched

    async def __aexit__(
        self,
        kind: type[BaseException] | None,
        error: BaseException | None,
        trace: TracebackType | None,
    ) -> None:
        """Free the lock, then announce the change unless it was refused."""
        touched = self._touched  # the next holder replaces it
        self._lock.release()
        if error is None:
            await self._on_change(touched)


def _unchanged(approved: Squad, squads: Sequence[Squad]) -> Squad:
    """Find a squad a change was decided on, refusing one that moved meanwhile."""
    if (found := next((s for s in squads if s == approved), None)) is None:
        raise SquadError(
            f"squad {approved.name} changed meanwhile; nothing was changed"
        )
    return found


class HeldSquads:
    """Holds the stored squads still while something about them changes."""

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

    async def all(self) -> list[Squad]:
        """List every squad, oldest first."""
        return await self._store.all()

    async def start_members_on(self, groups: Mapping[int, Sequence[str]]) -> None:
        """Set the permission groups squads start new members on, in one commit.

        Call it inside :meth:`holding`, so no member is made meanwhile.

        Args:
            groups: Each squad's group names, by its row id.
        """
        await self._store.set_permission_groups(groups)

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
    async def changing(
        self, squad: str, approved: Squad | None = None
    ) -> AsyncIterator[tuple[list[Squad], Squad]]:
        """Hold squads still while one of them is changed.

        Args:
            squad: The name of the squad about to change.
            approved: That squad as read before the change was decided on, if it
                must not have changed since.

        Yields:
            Every squad, and that one.

        Raises:
            SquadError: If there is no such squad, or it is not as approved.
        """
        async with self._held as touched:
            squads = await self._store.all()
            if approved is None:
                found = find(squads, squad)
            else:
                found = _unchanged(approved, squads)
            touched.add(found.key)
            yield squads, found
