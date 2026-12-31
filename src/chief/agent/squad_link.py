"""What the rest of chief asks of squads, without importing them.

The manager is built before the squad service (``chief.squads.service``), which
needs the manager; the service is attached afterwards.
"""

from collections.abc import AsyncIterator, Sequence
from contextlib import AbstractAsyncContextManager, asynccontextmanager
from pathlib import Path
from typing import TYPE_CHECKING, Any, Protocol

from chief.agent.inbox import WokenBy, one_each
from chief.gate_cards import AskApproval
from chief.hooks.context import SquadSeat
from chief.persistence.models import PeerMessageRow
from chief.provider.base import ToolCall
from chief.tools import ToolContext

if TYPE_CHECKING:  # a runtime import would cycle through the peer router
    from chief.peers.envelope import PeerMessage

STOPPED_TEXT = (
    "held: this session's squad is stopped; it carries on after /squad resume"
)
FINISHED_TEXT = "finished: this session's job is done, so it takes no more turns"


class DeleteRefusedError(Exception):
    """A session can't be deleted, guarded or not; the message says why."""


class SquadLink(Protocol):
    """The squad service as everything outside ``chief.squads`` sees it."""

    def deleting(self, thread_key: str) -> AbstractAsyncContextManager[None]:
        """Hold squads still while a session is deleted.

        Raises :class:`DeleteRefusedError` on entry for a leader with members.
        """
        ...

    def holding(self) -> AbstractAsyncContextManager[Sequence[Any]]:
        """Hold squads still, handing out every squad."""
        ...

    async def block(self, thread_key: str) -> str:
        """Describe a thread's squad and proxy for its system prompt."""
        ...

    async def instructions_file(self, thread_key: str) -> Path | None:
        """Find the squad Instructions.md a thread's prompt carries, if it has one.

        Only a squad's leader and members have one; any other thread gets None.
        """
        ...

    async def open_tasks(self, thread_key: str) -> str:
        """Name a squad session's open tasks, for a message just before its turn."""
        ...

    async def mail_messages(
        self, thread_key: str, rows: list[PeerMessageRow]
    ) -> list[dict[str, Any]]:
        """Build the user messages a thread reads its unread mail and posts as."""
        ...

    async def grouped(self) -> set[str]:
        """List every thread that leads or belongs to a squad."""
        ...

    async def leaders(self) -> dict[str, str]:
        """Map each member's thread to its leader's."""
        ...

    async def proxies(self) -> dict[str, str]:
        """Map each session that reaches the owner through a proxy to that proxy."""
        ...

    async def seat(self, thread_key: str) -> SquadSeat | None:
        """Look up the squad a thread leads or belongs to."""
        ...

    async def squad_keys_of(self, *thread_keys: str) -> list[str]:
        """List the keys of the squads these threads lead or are in, each once."""
        ...

    async def worktree(self, thread_key: str, *, leading: bool = False) -> Path | None:
        """Find the git worktree a squad's member works in, if it has one."""
        ...

    async def typing_refusal(self, thread_key: str) -> str | None:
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
        """Say why one session may not wake, wipe or change another."""
        ...

    async def message_problem(
        self, caller: str, target: str, *, answering: bool = False
    ) -> str | None:
        """Say why one session may not message another."""
        ...

    async def briefs_outside(self, caller: str, call: ToolCall) -> bool:
        """Report whether a leader's ``squad_task`` call gives a stranger new words."""
        ...

    async def with_task_text(self, caller: str, call: ToolCall) -> ToolCall:
        """Add the task text a leader's assignment to a stranger shows, if any."""
        ...

    async def outside_notes(
        self,
        sender: str,
        targets: Sequence[str],
        visible: Sequence[str],
        text: str,
        untrusted: bool = False,
    ) -> list["PeerMessage"]:
        """The notes for the leaders of the squads a message from outside reaches."""
        ...

    def new_key_problem(self, thread_key: str, channel: str) -> str | None:
        """Say why no new session may have a thread key; None when one may."""
        ...

    async def is_member(self, thread_key: str) -> bool:
        """Tell whether a thread is a squad's member; its leader is not."""
        ...

    async def stop_text(self, thread_key: str) -> str | None:
        """Say why a thread takes no model call; None when it may.

        Either its squad is stopped (which never holds the leader), or it is a
        temporary session that has finished.
        """
        ...

    async def finished(self) -> set[str]:
        """List the temporary sessions that have finished, squad gone or not."""
        ...

    def temporary(self, thread_key: str) -> bool:
        """Tell whether a thread was a temporary member when squads were last read."""
        ...

    def in_squad(self, thread_key: str) -> bool:
        """Tell whether a thread led or was in a squad when squads were last read."""
        ...

    def isolated(self, thread_key: str) -> bool:
        """Tell whether a thread leads or is in a squad with members talk off."""
        ...

    def cut_off(self, thread_key: str) -> bool:
        """Tell whether a thread is a member of a squad with members talk off."""
        ...

    async def charged_to(
        self, thread_key: str, woken_by: WokenBy = frozenset()
    ) -> str | None:
        """Name the squad a model call by this thread is charged to; None for none.

        A chat with others is charged to its squad's outside key, not the squad.

        Args:
            thread_key: The thread making the call.
            woken_by: Each sender of the mail that opened the turn, with the squad
                key that mail carries; empty for a typed turn.
        """
        ...

    async def limits_wake(self, sender: str, recipient: str) -> bool:
        """Tell whether mail from a sender is one whose wakes are limited."""
        ...


class NoSquads:
    """The link before a squad service is attached: no thread is in a squad."""

    @asynccontextmanager
    async def deleting(self, thread_key: str) -> AsyncIterator[None]:
        """Allow every delete."""
        yield

    @asynccontextmanager
    async def holding(self) -> AsyncIterator[Sequence[Any]]:
        """Hold nothing: there are no squads."""
        yield ()

    async def block(self, thread_key: str) -> str:
        """Return no text."""
        return ""

    async def instructions_file(self, thread_key: str) -> Path | None:
        """Return no file: there are no squads."""
        return None

    async def open_tasks(self, thread_key: str) -> str:
        """Return no text."""
        return ""

    async def mail_messages(
        self, thread_key: str, rows: list[PeerMessageRow]
    ) -> list[dict[str, Any]]:
        """Build one message per row, as there are no posts."""
        return await one_each(rows)

    async def grouped(self) -> set[str]:
        """Return no threads."""
        return set()

    async def leaders(self) -> dict[str, str]:
        """Return no members."""
        return {}

    async def proxies(self) -> dict[str, str]:
        """Return no proxies."""
        return {}

    async def seat(self, thread_key: str) -> SquadSeat | None:
        """Return no squad."""
        return None

    async def squad_keys_of(self, *thread_keys: str) -> list[str]:
        """Return no squad."""
        return []

    async def worktree(self, thread_key: str, *, leading: bool = False) -> Path | None:
        """Return no worktree."""
        return None

    async def typing_refusal(self, thread_key: str) -> str | None:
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

    async def message_problem(
        self, caller: str, target: str, *, answering: bool = False
    ) -> str | None:
        """Refuse nothing."""
        return None

    async def briefs_outside(self, caller: str, call: ToolCall) -> bool:
        """Return False: there are no tasks."""
        return False

    async def with_task_text(self, caller: str, call: ToolCall) -> ToolCall:
        """Return the call as it is: there are no tasks."""
        return call

    async def outside_notes(
        self,
        sender: str,
        targets: Sequence[str],
        visible: Sequence[str],
        text: str,
        untrusted: bool = False,
    ) -> list["PeerMessage"]:
        """Note nothing."""
        return []

    def new_key_problem(self, thread_key: str, channel: str) -> str | None:
        """Refuse nothing."""
        return None

    async def is_member(self, thread_key: str) -> bool:
        """Return False: no thread is a member."""
        return False

    async def stop_text(self, thread_key: str) -> str | None:
        """Hold nothing."""
        return None

    async def finished(self) -> set[str]:
        """Return no sessions."""
        return set()

    def temporary(self, thread_key: str) -> bool:
        """Return False: no thread is a member."""
        return False

    def in_squad(self, thread_key: str) -> bool:
        """Return False: no thread is in a squad."""
        return False

    def isolated(self, thread_key: str) -> bool:
        """Return False: no thread is isolated."""
        return False

    def cut_off(self, thread_key: str) -> bool:
        """Return False: no thread is cut off."""
        return False

    async def charged_to(
        self, thread_key: str, woken_by: WokenBy = frozenset()
    ) -> str | None:
        """Charge no squad."""
        return None

    async def limits_wake(self, sender: str, recipient: str) -> bool:
        """Limit no wake: there are no squads."""
        return False
