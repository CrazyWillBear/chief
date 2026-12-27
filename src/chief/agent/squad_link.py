"""What the session manager asks of squads, without importing them.

The manager is built before the squad service (``chief.squads.service``), which
needs the manager; the service is attached afterwards.
"""

from collections.abc import AsyncIterator
from contextlib import AbstractAsyncContextManager, asynccontextmanager
from typing import Protocol

STOPPED_TEXT = (
    "held: this session's squad is stopped; it carries on after /squad resume"
)


class DeleteRefusedError(Exception):
    """A session can't be deleted yet; the message says what to do first."""


class SquadLink(Protocol):
    """The squad service as the session manager sees it."""

    def deleting(self, thread_key: str) -> AbstractAsyncContextManager[None]:
        """Hold squads still while a session is deleted.

        Raises :class:`DeleteRefusedError` on entry for a leader with members.
        """
        ...

    async def block(self, thread_key: str) -> str:
        """Describe a thread's squad for its system prompt; empty with none."""
        ...

    async def grouped(self) -> set[str]:
        """List every thread that leads or belongs to a squad."""
        ...

    async def stopped(self, thread_key: str) -> bool:
        """Whether a thread is a member of a stopped squad (its leader is not)."""
        ...


class NoSquads:
    """The link before a squad service is attached: no thread is in a squad."""

    @asynccontextmanager
    async def deleting(self, thread_key: str) -> AsyncIterator[None]:
        """Allow every delete."""
        yield

    async def block(self, thread_key: str) -> str:
        """Return no text."""
        return ""

    async def grouped(self) -> set[str]:
        """Return no threads."""
        return set()

    async def stopped(self, thread_key: str) -> bool:
        """Return that nothing is stopped."""
        return False
