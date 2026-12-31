"""Boot phase for the sidebar's session statuses: what each chat is doing now."""

from collections.abc import Callable
from typing import Any

from chief.agent.manager import SessionManager
from chief.approvals import ApprovalBroker
from chief.peers.wake_limit import WakeLimit
from chief.persistence.squads import SquadStore
from chief.persistence.store import MessageStore
from chief.session_status import Board, SessionStatuses
from chief.subagents.pool import SubagentPool


def build_statuses(
    manager: SessionManager,
    pool: SubagentPool,
    approvals: ApprovalBroker,
    squads: SquadStore,
    store: MessageStore,
    wake_limit: WakeLimit,
    emit: Callable[[dict[str, Any]], None],
) -> SessionStatuses:
    """Build the chats' statuses, re-checked when a chat's turn lock is taken or let go.

    Args:
        manager: Says which chats hold their turn lock.
        pool: Says which chats have subagents running; its runs' starts and ends
            re-check their parent.
        approvals: The open approval cards.
        squads: The squads, and so which chats are stopped.
        store: Keeps each chat's last error.
        wake_limit: Says whose mail waits for each leader, as its wakes are limited.
        emit: Sends one status frame to every page.

    Returns:
        The statuses; the caller re-checks a chat when anything else moves it.
    """

    async def read_board() -> Board:
        return Board(
            squads=await squads.all(),
            cards=approvals.open_cards(),
            busy=manager.busy_threads(),
            subagents=frozenset(r.parent_key for r in pool.live(ending=True)),
            held=await wake_limit.waiting(),
        )

    statuses = SessionStatuses(read_board, store.error_of, store.set_error, emit)
    manager.set_on_busy(statuses.changed)
    pool.set_on_change(statuses.changed)
    manager.set_on_wipe(statuses.forget)
    manager.set_on_clear(statuses.cleared)
    return statuses
