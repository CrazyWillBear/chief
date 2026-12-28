"""The one guarded path for wiping a thread (``clear`` / ``delete``)."""

from collections.abc import Awaitable, Callable

from chief.agent.session import Session

StoreWipe = Callable[[str], Awaitable[None]]


async def wipe_thread(
    sessions: dict[str, Session], thread_key: str, op: StoreWipe
) -> bool:
    """Run a store wipe under the session lock, refusing mid-turn.

    The single guard for every caller (``session`` tool, ``/clear``, ``/prune``,
    web cockpit). A cached session starts over with an empty history. The caller
    keeps new sessions from being created until this returns.

    Args:
        sessions: Cached live sessions, keyed by thread.
        thread_key: Thread to wipe.
        op: The store operation that does the wipe.

    Returns:
        False, with nothing written, when a cached session is mid-turn; else
        True.
    """
    # Refuse mid-turn: the in-flight tail would commit orphan rows over the wipe.
    # Holding the lock across the wipe shuts the delete/clear TOCTOU a plain
    # ``is_busy`` pre-check leaves open. The session is emptied in place because a
    # message may already hold it, waiting for this lock.
    session = sessions.get(thread_key)
    if session is None:
        await op(thread_key)
        return True
    if session.busy:  # sync check; a turn already queued still runs before the wipe
        return False
    async with session.lock:
        await op(thread_key)
        session.restart([])
    return True
