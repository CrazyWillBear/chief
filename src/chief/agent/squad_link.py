"""What the rest of chief asks of squads, without importing them.

The manager is built before the squad service (``chief.squads.service``), which
needs the manager; the service is attached afterwards.
"""

from collections.abc import AsyncIterator
from contextlib import AbstractAsyncContextManager, asynccontextmanager
from typing import Protocol

from chief.hooks.context import SquadSeat

STOPPED_TEXT = (
    "held: this session's squad is stopped; it carries on after /squad resume"
)


class DeleteRefusedError(Exception):
    """A session can't be deleted yet; the message says what to do first."""


class SquadLink(Protocol):
    """The squad service as everything outside ``chief.squads`` sees it."""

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

    async def leaders(self) -> dict[str, str]:
        """Map each member's thread to its leader's."""
        ...

    async def seat(self, thread_key: str) -> SquadSeat | None:
        """Look up the squad a thread leads or belongs to."""
        ...

    async def view_only(self, thread_key: str) -> str | None:
        """Say why the owner can't type to a thread; None when they can."""
        ...

    async def instructs(self, caller: str, target: str) -> bool:
        """Report whether ``caller`` leads the squad ``target`` is a member of."""
        ...

    async def reach_problem(
        self, caller: str, target: str, *, wipes: bool = False
    ) -> str | None:
        """Say why one session may not message, wake or wipe another."""
        ...

    async def is_member(self, thread_key: str) -> bool:
        """Tell whether a thread is a squad's member; its leader is not."""
        ...

    async def stopped(self, thread_key: str) -> bool:
        """Whether a thread is a member of a stopped squad (its leader is not)."""
        ...

    async def charged_to(
        self, thread_key: str, woken_by: frozenset[str] = frozenset()
    ) -> str | None:
        """Name the squad a model call by this thread is charged to; None for none.

        Args:
            thread_key: The thread making the call.
            woken_by: The senders of the mail that opened the turn; empty for a
                typed turn.
        """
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

    async def leaders(self) -> dict[str, str]:
        """Return no members."""
        return {}

    async def seat(self, thread_key: str) -> SquadSeat | None:
        """Return no squad."""
        return None

    async def view_only(self, thread_key: str) -> str | None:
        """Refuse nothing."""
        return None

    async def instructs(self, caller: str, target: str) -> bool:
        """Report that no session directs another."""
        return False

    async def reach_problem(
        self, caller: str, target: str, *, wipes: bool = False
    ) -> str | None:
        """Refuse nothing."""
        return None

    async def is_member(self, thread_key: str) -> bool:
        """Return False: no thread is a member."""
        return False

    async def stopped(self, thread_key: str) -> bool:
        """Return that nothing is stopped."""
        return False

    async def charged_to(
        self, thread_key: str, woken_by: frozenset[str] = frozenset()
    ) -> str | None:
        """Charge no squad."""
        return None
