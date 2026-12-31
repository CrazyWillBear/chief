"""Which subagent turns a squad member may run, apart from everyone else's.

A member's turns share a pool of their own, and one member may hold at most
``per_member`` of it, so a member that fans out can't take every slot. The
owner's sessions keep the shared ``subagents.max_concurrent`` semaphore.
"""

import asyncio
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager

# A squad member's subagent turns running at once, at most, from one member.
MEMBER_SUBAGENTS = 3


class MemberSlots:
    """Holds the subagent turns of squad members and of everyone else."""

    def __init__(
        self,
        total: int,
        per_member: int,
        is_member: Callable[[str], Awaitable[bool]],
    ) -> None:
        """Size the pool.

        Args:
            total: Member subagent turns running at once, across all members.
            per_member: Most of those one member may hold.
            is_member: Tells whether a parent thread is a squad member.
        """
        self.resize(total)
        self._per_member = per_member
        self._is_member = is_member
        self._mine: dict[str, asyncio.Semaphore] = {}

    def resize(self, total: int) -> None:
        """Change how many members' subagent turns run at once.

        Turns already running keep their slot, so it can be passed until they end.

        Args:
            total: The cap, across all members.
        """
        self._pool = asyncio.Semaphore(total)

    @asynccontextmanager
    async def hold(
        self, parent_key: str, others: asyncio.Semaphore
    ) -> AsyncIterator[None]:
        """Hold a slot for one subagent turn.

        Args:
            parent_key: The thread the run's parent is.
            others: The shared semaphore a non-member takes.
        """
        if not await self._is_member(parent_key):
            async with others:
                yield
            return
        mine = self._mine.setdefault(parent_key, asyncio.Semaphore(self._per_member))
        # The member's own cap first: its queued runs then hold no shared slot.
        async with mine, self._pool:
            yield
