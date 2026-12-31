"""iMessage's side of setting up a chat: who people and groups are, and their names."""

import asyncio
import re
import sqlite3
from pathlib import Path
from typing import Any

from chief.adapters.imessage_store import group_chats, groups_named
from chief.agent.text_owner import IMESSAGE_CHANNEL
from chief.chats.channel import ChatError, ChatTarget
from chief.contacts import Roster
from chief.monitors.predicate import chat_predicate
from chief.monitors.transcript import quote
from chief.policy import GROUP_THREAD, bare_handle, is_address, owner_audience
from chief.recipients import REPLY
from chief.web.chat_names import ChatNames

# As Messages writes a phone number: the thread key must equal it exactly.
_FULL_NUMBER = re.compile(r"\+\d{7,15}")
# What no address has in it, as in ``Bob <bob@x.com>,``: no message comes from that.
_NOT_IN_ADDRESS = frozenset("<>, ")
# What wraps an address. Only at its ends, as ``o'brien@x.com`` is an address.
_WRAPPERS = "()[]{}\"'“”‘’"
_OWNERS_TEXTS = (
    "chief also reads the Messages of your own account, so what this person texts "
    "you there reaches the chat too"
)


class IMessageChats:
    """Finds people by number, email or contact name, and groups by name or id."""

    name = IMESSAGE_CHANNEL
    answer_with = REPLY

    def __init__(
        self,
        db_path: Path,
        roster: Roster,
        owner_handles: tuple[str, ...],
        self_handles: tuple[str, ...],
        *,
        reads_owners: bool,
    ) -> None:
        """Point at chief's Messages and the contacts.

        Args:
            db_path: Chief's own ``chat.db``: it can send only to groups it is in.
            roster: Names people by handle.
            owner_handles: The owner's handles, whose chat is never set up here.
            self_handles: Chief's own handles, whose chat would be with itself.
            reads_owners: Whether the owner's own ``chat.db`` is read as well.
        """
        self._db_path = db_path
        self._roster = roster
        self._owner_handles = owner_handles
        self._self_handles = self_handles
        self._reads_owners = reads_owners
        self._labels = ChatNames([db_path], roster)

    async def find(self, who: str) -> ChatTarget:
        """See :meth:`chief.chats.channel.ChatChannel.find`."""
        try:
            return await asyncio.to_thread(self._find, who.strip())
        except sqlite3.Error as error:
            raise ChatError(f"can't read Messages to look for it: {error}") from error

    def watch(self, thread_key: str) -> dict[str, Any]:
        """See :meth:`chief.chats.channel.ChatChannel.watch`."""
        return chat_predicate(thread_key)

    async def named(self, name: str) -> list[str]:
        """See :meth:`chief.chats.channel.ChatChannel.named`."""
        return await asyncio.to_thread(self._roster.handles_named, name)

    async def save_name(self, thread_key: str, name: str) -> None:
        """See :meth:`chief.chats.channel.ChatChannel.save_name`."""
        await asyncio.to_thread(self._roster.add, thread_key, name)

    async def forget_name(self, thread_key: str, name: str) -> None:
        """See :meth:`chief.chats.channel.ChatChannel.forget_name`."""
        await asyncio.to_thread(self._roster.remove, thread_key, name)

    def _find(self, who: str) -> ChatTarget:
        if not who:
            raise ChatError("say who the chat is with")
        if GROUP_THREAD.match(who):
            return self._group(who.lower())
        if is_address(who):
            return self._person(who)
        people = self._roster.handles_named(who)
        groups = groups_named(self._db_path, who)
        if len(people) + len(groups) > 1:
            listed = [*people, *(f"{key} (a group)" for key in groups)]
            raise ChatError(
                f"{who!r} could be any of: {', '.join(listed)}; ask the owner which "
                "one, then give that number, email or group id"
            )
        if people:
            return self._person(people[0])
        if groups:
            return self._group(groups[0])
        raise ChatError(
            f"no contact or group chief is in is called {who!r}; give a person's "
            "number with its country code or their email, or a group's exact name"
        )

    def _person(self, who: str) -> ChatTarget:
        handle = bare_handle(who).lower()
        # Not printable is a control character, and any white space but a plain space.
        more = _NOT_IN_ADDRESS.intersection(handle) or not handle.isprintable()
        if more or handle != handle.strip(_WRAPPERS):
            raise ChatError(f"{who!r} has more in it than an address; give that alone")
        if "@" not in handle and not _FULL_NUMBER.fullmatch(handle):
            raise ChatError(
                f"{who} needs its country code, like +15551234567, or nothing it "
                "sends would be recognised"
            )
        if owner_audience(self.name, handle, self._owner_handles):
            raise ChatError(f"{who} is the owner's, whose chat is always there")
        if owner_audience(self.name, handle, self._self_handles):
            raise ChatError(f"{who} is chief's own, so nobody else is there")
        name = self._labels.names([handle]).get(handle, "")
        note = _OWNERS_TEXTS if self._reads_owners else ""
        return ChatTarget(handle, name, is_group=False, note=note)

    def _group(self, key: str) -> ChatTarget:
        if not GROUP_THREAD.match(key):
            raise ChatError(f"chief can't send to that kind of group ({key})")
        group = group_chats(self._db_path, [key]).get(key)
        if group is None:
            raise ChatError(f"chief is not in a group with the id {key}")
        # What the page calls it, whose mark a caller that knows it is one needn't see.
        label = self._labels.names([key]).get(key, key).removeprefix("Group: ")
        # Its people choose its name, so who they are is what tells it apart. Sorted,
        # so only a change of people changes the note.
        names = self._labels.names(group.handles)
        people = [quote(names.get(h, h)) for h in sorted(group.handles)]
        note = f"its people: {', '.join(people) or 'nobody Messages lists'}"
        return ChatTarget(key, label, is_group=True, note=note)
