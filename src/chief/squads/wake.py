"""Running what a stopped squad held for a session that has left it."""

from collections.abc import Callable, Iterable

from chief.agent.manager import SessionManager

# (channel, thread): run the turn a session's transcript still owes.
Wake = Callable[[str, str], None]


async def wake_held(
    manager: SessionManager, wake: Wake, threads: Iterable[str]
) -> None:
    """Wake sessions a stopped squad no longer holds, skipping any that is gone.

    Args:
        manager: Finds each session's channel.
        wake: Runs a session's held input.
        threads: The sessions' thread keys.
    """
    for thread_key in threads:
        channel = await manager.channel(thread_key)
        if channel is not None:
            wake(channel, thread_key)
