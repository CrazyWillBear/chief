"""What the rest of chief asks of squads, without importing them.

The manager is built before the squad service (``chief.squads.service``), which
needs the manager; the service is attached afterwards.
"""

from collections.abc import AsyncIterator
from contextlib import AbstractAsyncContextManager, asynccontextmanager
from pathlib import Path
from typing import Protocol

from chief.gate_cards import AskApproval
from chief.hooks.context import SquadSeat
from chief.tools import ToolContext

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
        """Describe a thread's squad and proxy for its system prompt."""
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

    async def worktree(self, thread_key: str) -> Path | None:
        """Find the git worktree a squad's member works in, if it has one."""
        ...

    async def view_only(self, thread_key: str) -> str | None:
        """Say why the owner can't type to a thread; None when they can."""
        ...

    async def instructs(self, caller: str, target: str) -> bool:
        """Report whether ``caller`` leads ``target``'s squad or is its proxy."""
        ...

    async def ask_proxy(
        self, ask: AskApproval | None, context: ToolContext, who: str, through: str
    ) -> str:
        """Show or change a session's proxy, asking the owner before a change.

        Raises ``ValueError`` when the change can't be made.
        """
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

    async def worktree(self, thread_key: str) -> Path | None:
        """Return no worktree."""
        return None

    async def view_only(self, thread_key: str) -> str | None:
        """Refuse nothing."""
        return None

    async def instructs(self, caller: str, target: str) -> bool:
        """Report that no session directs another."""
        return False

    async def ask_proxy(
        self, ask: AskApproval | None, context: ToolContext, who: str, through: str
    ) -> str:
        """Refuse every change."""
        raise ValueError("no session can have a proxy here")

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
