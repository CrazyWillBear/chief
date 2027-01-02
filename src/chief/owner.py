"""Which threads are the owner's own, and where chief reaches the owner."""

from chief.config import Config
from chief.policy import owner_audience

WEB_MAIN = "web:main"

#: What anyone is told who tries to delete Main.
MAIN_STAYS = "Main can never be deleted"


def owner_thread(channel: str, thread: str, owner_handles: tuple[str, ...]) -> bool:
    """Tell whether a thread is Main or the owner's own iMessage thread.

    Args:
        channel: The thread's channel.
        thread: The thread key.
        owner_handles: The owner's iMessage handles.
    """
    if channel == "imessage":
        return owner_audience(channel, thread, owner_handles)
    return thread == WEB_MAIN


def deletable(thread: str) -> bool:
    """Tell whether a thread may ever be deleted: every one but Main.

    ``SessionManager.delete`` enforces it; a guard is another question.

    Args:
        thread: The thread key.
    """
    return thread != WEB_MAIN


def primary_target(config: Config) -> tuple[str, str]:
    """Pick the owner's primary channel: their iMessage thread, else the web UI.

    Args:
        config: Settings naming whether iMessage is on and the owner's handles.

    Returns:
        The ``(channel, thread)`` pair to reach the owner on.
    """
    if config.imessage_enabled and config.imessage_owner_handles:
        return "imessage", config.imessage_owner_handles[0]
    return "web", WEB_MAIN
