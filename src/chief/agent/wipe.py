"""The one guarded path for wiping a thread (``clear`` / ``delete``)."""

import asyncio
from collections.abc import Awaitable, Callable
from typing import Literal

from chief.agent.session import Session

StoreWipe = Callable[[str], Awaitable[None]]

#: Who asks for a wipe; only the owner may clear a guarded session.
Actor = Literal["owner", "agent", "schedule"]

#: What the owner is told when a guard keeps a session from being deleted.
UNGUARD_FIRST = "it is guarded; unguard it first"

#: What anyone is told who tries to delete Main.
MAIN_STAYS = "Main can never be deleted"


class ShieldedError(Exception):
    """A session is guarded, which refuses this wipe."""

    def __init__(self, thread_key: str) -> None:
        """Phrase the refusal.

        Args:
            thread_key: The guarded session.
        """
        super().__init__(f"{thread_key} is guarded; only the owner can remove it.")


async def wipe_thread(
    sessions: dict[str, Session], thread_key: str, op: StoreWipe
) -> bool:
    """Run a store wipe under the session lock, refusing mid-turn or queued turns.

    The single guard for every caller (``session`` tool, ``/clear``, ``/prune``,
    web cockpit). A cached session starts over with an empty history. The caller
    keeps new sessions from being created until this returns.

    Args:
        sessions: Cached live sessions, keyed by thread.
        thread_key: Thread to wipe.
        op: The store operation that does the wipe.

    Returns:
        False, with nothing written, when a cached session is mid-turn or has a
        turn queued for it; else True.
    """
    # Never wait for the lock: a queued turn may need a lock the wiper holds (the
    # create lock, a squad's), so waiting here can deadlock. A zero timeout makes
    # acquire refuse exactly when it would suspend, i.e. when the lock is held or a
    # queued turn is next in line for it.
    # The session is emptied in place because a message may already hold it.
    session = sessions.get(thread_key)
    if session is None:
        await op(thread_key)
        return True
    try:
        async with asyncio.timeout(0):
            await session.lock.acquire()
    except TimeoutError:
        return False
    try:
        await op(thread_key)
        session.restart([])
    finally:
        session.lock.release()
    return True
