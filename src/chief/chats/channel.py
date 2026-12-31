"""What a messaging channel supplies so chats on it can be set up."""

from dataclasses import dataclass
from typing import Any, Protocol


class ChatError(Exception):
    """A chat can't be set up or stopped; the message is for whoever asked."""


@dataclass(frozen=True)
class ChatTarget:
    """A person or group, as their channel knows them.

    Attributes:
        thread_key: The thread their messages arrive on.
        name: What the owner sees them called; "" for a person with no name yet.
        is_group: Whether it is a group.
        note: Anything about the channel the owner should know before a yes.
    """

    thread_key: str
    name: str
    is_group: bool
    note: str = ""


class ChatChannel(Protocol):
    """One kind of messaging, as setting up a chat needs it."""

    @property
    def name(self) -> str:
        """The channel's name, on its sessions and its bus events."""

    @property
    def answer_with(self) -> str:
        """The tool a session on this channel answers its chat with."""

    async def find(self, who: str) -> ChatTarget:
        """Find a person or group.

        Args:
            who: A name or an address, as the owner would say it.

        Raises:
            ChatError: If there is no such person or group, or more than one.
        """

    def watch(self, thread_key: str) -> dict[str, Any]:
        """Return the monitor predicate that matches that chat's messages alone.

        Args:
            thread_key: The chat's thread.
        """

    async def named(self, name: str) -> list[str]:
        """List the addresses of the people who have a name already.

        Args:
            name: A display name.
        """

    async def save_name(self, thread_key: str, name: str) -> None:
        """Name a person who has no name yet.

        Args:
            thread_key: Their thread.
            name: Their display name.

        Raises:
            OSError: If the name can't be saved; nothing is changed.
        """

    async def forget_name(self, thread_key: str, name: str) -> None:
        """Undo :meth:`save_name`.

        Args:
            thread_key: Their thread.
            name: The name that was saved.

        Raises:
            OSError: If the name can't be taken out again.
        """
