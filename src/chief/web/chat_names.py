"""Names the web page shows for chats: the owner's own, and iMessage's.

A group's Messages name or its people, and a one-to-one chat's contact name. Read on
every call, so a rename or a contacts edit shows on the next one. A locked store keeps
the labels of its last good read; one that cannot be read gives none, and the page keeps
today's text.
"""

import logging
import sqlite3
import unicodedata
from collections.abc import Sequence
from pathlib import Path

from chief.adapters.imessage_store import GroupChat, group_chats
from chief.contacts import Roster
from chief.policy import is_address
from chief.session_status import cut_line

logger = logging.getLogger(__name__)

NAME_MAX = 60  # a chat's name on the page
PERSON_MAX = 24  # one person's name in a group's list of people
RESERVED = frozenset({"main", "new chat"})  # labels the page gives its own chats
ZWJ = "\u200d"  # kept, so emoji sequences such as family emoji stay whole
# Drawn as empty space though Unicode calls them letters or symbols: the Hangul
# fillers, the blank braille pattern and the null notehead.
BLANKS = dict.fromkeys(map(ord, "\u115f\u1160\u3164\uffa0\u2800\U0001d159"), " ")


def _seen(text: str) -> str:
    """The text as a reader sees it: no joiners, marks or controls, one line."""
    kept = "".join(
        c for c in text if c.isspace() or unicodedata.category(c)[0] not in "CM"
    )
    return " ".join(kept.split())


def _clean(raw: str, limit: int) -> str:
    """Drop invisible and control characters, then make one line cut to the limit.

    Characters that only look blank count as spaces.

    Args:
        raw: A chat's name, a contact's name or a handle.
        limit: The most characters the result may have.

    Returns:
        The cleaned text, empty when nothing visible is left.
    """
    kept = "".join(
        c
        for c in raw.translate(BLANKS)
        if c.isspace() or c == ZWJ or unicodedata.category(c)[0] != "C"
    )
    line = cut_line(kept, limit)
    return line if _seen(line) else ""


def owner_name(raw: str) -> str:
    """Clean the name the owner gives a chat.

    Args:
        raw: What the owner typed; blank takes the name away.

    Raises:
        ValueError: If nothing in it shows, or the page keeps it for its own chats.
    """
    name = _clean(raw, NAME_MAX)
    if raw.strip() and not name:
        raise ValueError("nothing in that name can be seen")
    if _seen(name).casefold() in RESERVED:
        raise ValueError(f"{name} is a name the page keeps for its own chats")
    return name


def contact_name(raw: str | None, limit: int) -> str | None:
    """Clean and cut a contact's name; None when blank or a name the page reserves.

    Args:
        raw: The name.
        limit: The most characters the result may have.
    """
    name = _clean(raw or "", limit)
    return None if not name or _seen(name).casefold() in RESERVED else name


def _people(handles: Sequence[str], contacts: dict[str, str]) -> list[str]:
    """Each person in a group by contact name, else by handle; contact names first."""
    named: list[str] = []
    plain: list[str] = []
    for handle in handles:
        if name := contact_name(contacts.get(handle), PERSON_MAX):
            named.append(name)
        elif label := _clean(handle, PERSON_MAX):
            plain.append(label)
    return list(dict.fromkeys(named + plain))


def _group_label(group: GroupChat, contacts: dict[str, str]) -> str | None:
    """A group's Messages name marked as a group, else its people shortened."""
    # The marker leads because the page cuts a long label at its end.
    if name := _clean(group.name, NAME_MAX):
        return f"Group: {name}"
    people = _people(group.handles, contacts)
    if len(people) > 3:
        return f"{people[0]}, {people[1]} and {len(people) - 2} more"
    if len(people) > 1:
        return f"{', '.join(people[:-1])} and {people[-1]}"
    return f"Group: {people[0]}" if people else None


def _label(
    thread: str, group: GroupChat | None, contacts: dict[str, str]
) -> str | None:
    """One chat's label, or None when today's text is right."""
    if group is not None:
        return _group_label(group, contacts)
    if name := contact_name(contacts.get(thread), NAME_MAX):
        return name
    # The marker keeps a sender id such as "Main" from passing for the page's own chat.
    sender = _clean(thread, NAME_MAX)
    if not is_address(thread) and any(c.isalpha() for c in sender):
        return f"SMS: {sender}"
    return None


def _is_locked(err: Exception) -> bool:
    """Whether a read failed only because another process holds the store."""
    # The low byte is the primary code; the rest says which kind of busy it was.
    code = getattr(err, "sqlite_errorcode", 0)
    return code & 0xFF == sqlite3.SQLITE_BUSY


class ChatNames:
    """Says what iMessage chats are called on the web page."""

    def __init__(self, stores: Sequence[Path], roster: Roster) -> None:
        """Point at the chat.db files and the contacts roster; nothing is read yet.

        Args:
            stores: The chat.db files, read in order. A later one is read only for
                the chats the earlier ones do not hold.
            roster: The contacts roster that names handles.
        """
        self._stores = list(stores)
        self._roster = roster
        self._unreadable: set[Path] = set()
        self._last_read: dict[Path, dict[str, GroupChat]] = {}

    def names(self, threads: Sequence[str]) -> dict[str, str]:
        """Give each chat its label where it has one.

        Args:
            threads: The iMessage thread keys to name.

        Returns:
            Thread key to label. A chat without a label is left out. Never raises.
        """
        groups = self._groups(threads)
        handles = {h for group in groups.values() for h in group.handles}
        handles.update(t for t in threads if t not in groups)
        contacts = self._roster.names_for(handles)
        labels: dict[str, str] = {}
        for thread in threads:
            if label := _label(thread, groups.get(thread), contacts):
                labels[thread] = label
        return labels

    def _groups(self, threads: Sequence[str]) -> dict[str, GroupChat]:
        """The groups among the threads; the first store that holds one wins."""
        found: dict[str, GroupChat] = {}
        for store in self._stores:
            missing = [t for t in threads if t not in found]
            if not missing:
                break
            try:
                read = group_chats(store, missing)
            except (sqlite3.Error, OSError) as err:
                if _is_locked(err):
                    logger.info("Messages %s locked; using its last good read", store)
                    last = self._last_read.get(store, {})
                    found.update({t: last[t] for t in missing if t in last})
                    continue
                if store not in self._unreadable:
                    logger.warning(
                        "Messages %s unreadable; chats show their numbers: %s",
                        store,
                        err,
                    )
                    self._unreadable.add(store)
                continue
            self._unreadable.discard(store)
            self._last_read[store] = read
            found.update(read)
        return found
