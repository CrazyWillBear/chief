"""Messages ``chat.db`` read layer: poll query + executor, cursor, decoding.

The concerns living here:

* the SQL that selects candidate rows past the cursor, and the read-only
  sqlite executors that run it (:func:`open_ro`, :func:`fetch_rows`,
  :func:`head_rowid`), plus the tapback and threaded-reply columns that answer
  approval cards (:data:`TAPBACK_ANSWERS`, :func:`target_guid`,
  :func:`own_text`);
* where chief is in each store — :mod:`.imessage_cursor`;
* reading a row's ``date`` as when it was sent (:func:`sent_at`);
* finding a message by its guid (:func:`has_guid`), which is the same in every
  store that holds it;
* a group chat's name and participants, for the page to name it
  (:func:`group_chats`), and the groups that have a name (:func:`groups_named`);
* extracting a row's text — which on modern macOS is NOT always in
  ``message.text``. A row, such as each of chief's own sends, can hold its
  body only in ``message.attributedBody``, an Apple ``streamtyped``
  (NSAttributedString) blob with ``text`` left NULL.
"""

import sqlite3
import time
from collections.abc import Sequence
from contextlib import closing
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

# Candidate rows past the cursor: real inbound texts only (is_from_me = 0), so
# neither chief's own sends nor, in the owner's store, the owner's poll back.
# associated_message_type 0 is a message and 2000-2002 the tapbacks that answer
# a card (everything else is dropped); a tapback needs no body. ``group_chat`` carries a
# group's chat_identifier and is NULL for one-to-one chats — one column for
# both "is this a group" and "which group", so a group message can thread on
# the conversation instead of on whoever spoke. A body counts when text is
# present OR an attributedBody blob is (some rows carry only the latter).
POLL_QUERY = (
    "SELECT message.ROWID AS rowid, handle.id AS sender, message.text AS text, "
    "MAX(CASE WHEN (chat.style IS NOT NULL AND chat.style != 45) "
    "OR chat.room_name IS NOT NULL THEN chat.chat_identifier END) AS group_chat, "
    "message.attributedBody AS body, message.date AS date, "
    "message.guid AS guid, message.associated_message_type AS kind, "
    "message.associated_message_guid AS target, "
    "message.thread_originator_guid AS origin "
    "FROM message JOIN handle ON message.handle_id = handle.ROWID "
    "LEFT JOIN chat_message_join ON chat_message_join.message_id = message.ROWID "
    "LEFT JOIN chat ON chat.ROWID = chat_message_join.chat_id "
    "WHERE message.ROWID > ? "
    "AND message.associated_message_type IN (0, 2000, 2001, 2002) "
    "AND (message.associated_message_type != 0 "
    "OR (message.text IS NOT NULL AND message.text != '') "
    "OR message.attributedBody IS NOT NULL) "
    "AND message.is_from_me = 0 "
    "GROUP BY message.ROWID ORDER BY message.ROWID ASC LIMIT ?"
)
# A group's name and participants, for the identifiers asked about. Same group
# rule as POLL_QUERY; a one-to-one chat has no name to read and is left out.
_IS_GROUP = (
    "((chat.style IS NOT NULL AND chat.style != 45) OR chat.room_name IS NOT NULL)"
)
NAMED_GROUPS_QUERY = (
    "SELECT chat_identifier, display_name FROM chat "
    f"WHERE display_name != '' AND {_IS_GROUP} ORDER BY ROWID DESC"
)
GROUPS_QUERY = (
    "SELECT chat.chat_identifier, chat.display_name, handle.id "
    "FROM chat LEFT JOIN chat_handle_join ON chat_handle_join.chat_id = chat.ROWID "
    "LEFT JOIN handle ON handle.ROWID = chat_handle_join.handle_id "
    "WHERE chat.chat_identifier IN ({marks}) "
    f"AND {_IS_GROUP} "
    "ORDER BY chat.ROWID DESC, handle.ROWID"
)
HEAD_QUERY = "SELECT COALESCE(MAX(ROWID), 0) FROM message"
# Chief's newest sends to the owner's one-to-one chat (style 45), read newest first.
READ_QUERY = (
    "SELECT message.date_read, message.date FROM message "
    "JOIN chat_message_join ON chat_message_join.message_id = message.ROWID "
    "JOIN chat ON chat.ROWID = chat_message_join.chat_id "
    "WHERE chat.chat_identifier = ? AND chat.style = 45 AND message.is_from_me = 1 "
    "ORDER BY message.ROWID DESC LIMIT ?"
)
# Bounds the scan every poll. A read stamp past these sends goes unseen, so the
# mark stops advancing until one of the newest sends is read.
# ponytail: a fixed scan window, not a per-chat cursor; upgrade if reads lag.
READ_SCAN_LIMIT = 20
OWN_TEXT_QUERY = (
    "SELECT text, attributedBody FROM message WHERE guid = ? AND is_from_me = 1"
)
# Only a copy the poll has already read counts: one sitting unread past the
# store's position is still to come, and hiding behind it loses the message.
# is_from_me = 0 because the poll never reads the owner's own sends, even below
# the position, and those carry the same guid as chief's inbound copy.
GUID_QUERY = (
    "SELECT 1 FROM message WHERE guid = ? AND is_from_me = 0 "
    "AND ROWID > ? AND ROWID <= ? LIMIT 1"
)
# What each tapback answers a card with: 👍 like, ❤️ love, 👎 dislike.
TAPBACK_ANSWERS = {2001: "yes", 2000: "always", 2002: "no"}
POLL_BATCH_LIMIT = 200
# The page waits on this read, so it gives up on a locked store far sooner.
GROUPS_TIMEOUT = 0.2

# ``message.date`` counts from 2001-01-01 UTC, not 1970. Nothing chief polls
# predates iMessage, so an earlier date is unset or corrupt.
APPLE_EPOCH = datetime(2001, 1, 1, tzinfo=UTC).timestamp()
IMESSAGE_LAUNCH = datetime(2011, 10, 12, tzinfo=UTC).timestamp()

_NSSTRING = b"NSString"


def sent_at(date: int) -> float:
    """Convert a row's ``message.date`` to the epoch seconds it was sent.

    The unit is whichever makes the date a real moment: nanoseconds on a store
    written since macOS 10.13, seconds in the older rows an upgraded store kept
    (the two ranges never overlap). A date that is neither — unset (0),
    negative, from before iMessage, or in the future — gives the time now:
    chief cannot say when it was sent, only that it has it.

    Args:
        date: The raw ``message.date``.

    Returns:
        When the row was sent, in epoch seconds.
    """
    now = time.time()
    for per_second in (1e9, 1.0):
        sent = APPLE_EPOCH + date / per_second
        if IMESSAGE_LAUNCH <= sent <= now:
            return sent
    return now


def decode_attributed_body(data: bytes) -> str:
    """Pull the plain text out of a ``streamtyped`` attributedBody blob.

    The text is a length-prefixed UTF-8 run right after the ``NSString`` class
    marker: a ``+`` (0x2b) token, then the length as a single byte, or 0x81
    followed by a little-endian uint16, or 0x82 followed by a uint32. Anything
    unrecognised decodes to "" — callers treat an empty body as no message.

    Args:
        data: The raw ``attributedBody`` blob.

    Returns:
        The decoded text, or "" if none was found.
    """
    marker = data.find(_NSSTRING)
    if marker < 0:
        return ""
    plus = data.find(b"+", marker + len(_NSSTRING))
    if plus < 0 or plus + 1 >= len(data):
        return ""
    i = plus + 1
    length = data[i]
    i += 1
    if length == 0x81:
        length = int.from_bytes(data[i : i + 2], "little")
        i += 2
    elif length == 0x82:
        length = int.from_bytes(data[i : i + 4], "little")
        i += 4
    return data[i : i + length].decode("utf-8", "replace")


def text_of(text: object, body: object) -> str:
    """Pick a row's text: ``message.text`` when set, else the decoded body.

    Args:
        text: The row's ``message.text`` column.
        body: The row's ``attributedBody`` column.

    Returns:
        The text, or "" when neither holds any.
    """
    if text:
        return str(text)
    if isinstance(body, (bytes, bytearray)):
        return decode_attributed_body(bytes(body))
    return ""


def open_ro(db_path: Path, timeout: float = 5.0) -> closing[sqlite3.Connection]:
    """Open a ``chat.db`` read-only, closed when the ``with`` block exits.

    Args:
        db_path: The ``chat.db`` to read.
        timeout: How many seconds a read waits for a locked store.

    Returns:
        A context manager yielding the connection.
    """
    return closing(
        sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=timeout)
    )


#: One polled row: (rowid, sender, text, group_chat, date, guid, kind, target,
#: origin); ``date`` is the raw ``message.date``, 0 when the store has none.
#: ``kind`` is ``associated_message_type`` (0 is a message), ``target`` the guid
#: a tapback reacts to, ``origin`` the guid a threaded reply answers.
PolledRow = tuple[int, str, str, str | None, int, str, int, str, str]


def fetch_rows(db_path: Path, after: int) -> list[PolledRow]:
    """Run :data:`POLL_QUERY` read-only and coerce the rows.

    Synchronous; callers thread it off the loop.

    Args:
        db_path: The ``chat.db`` to read.
        after: Only rows with a greater rowid are returned.

    Returns:
        Up to a batch of rows, oldest first.
    """
    with open_ro(db_path) as conn:
        cur = conn.execute(POLL_QUERY, (after, POLL_BATCH_LIMIT))
        return [
            (
                int(r[0]),
                str(r[1]),
                text_of(r[2], r[4]),
                None if r[3] is None else str(r[3]),
                int(r[5] or 0),
                str(r[6] or ""),
                int(r[7]),
                str(r[8] or ""),
                str(r[9] or ""),
            )
            for r in cur.fetchall()
        ]


def last_rowid_sent_by(db_path: Path, when: float) -> int:
    """Return the highest rowid whose message was sent at or before ``when``.

    Walks back from the head, so only the rows sent after ``when`` are read.

    Args:
        db_path: The ``chat.db`` to read.
        when: Epoch seconds.

    Returns:
        That rowid, or 0 when every row was sent after ``when``.
    """
    with open_ro(db_path) as conn:
        for rowid, date in conn.execute(
            "SELECT ROWID, date FROM message ORDER BY ROWID DESC"
        ):
            if sent_at(date or 0) <= when:
                return int(rowid)
    return 0


def head_rowid(db_path: Path) -> int:
    """Return the store's current max rowid, where a first boot starts.

    Args:
        db_path: The ``chat.db`` to read.

    Returns:
        The highest rowid, or 0 for an empty store.
    """
    with open_ro(db_path) as conn:
        return int(conn.execute(HEAD_QUERY).fetchone()[0])


def target_guid(associated: str) -> str:
    """Strip a tapback's ``associated_message_guid`` down to the message's guid.

    Args:
        associated: ``p:<part>/<GUID>``, ``bp:<GUID>`` or a bare guid.

    Returns:
        The guid of the message reacted to.
    """
    if associated.startswith("bp:"):
        return associated[3:]
    if associated.startswith("p:"):
        return associated.partition("/")[2]
    return associated


def read_up_to(db_path: Path, handle: str) -> float | None:
    """Find how far the owner has read chief's texts in their one-to-one chat.

    Args:
        db_path: Chief's own ``chat.db``; the owner's copy is never read here.
        handle: The owner's handle, which names the one-to-one chat.

    Returns:
        When the newest of chief's recent sends the owner has read was sent, in
        epoch seconds; None when none of the recent sends has a read stamp.
    """
    with open_ro(db_path) as conn:
        for date_read, date in conn.execute(READ_QUERY, (handle, READ_SCAN_LIMIT)):
            if date_read:
                return sent_at(date or 0)
    return None


def own_text(db_path: Path, guid: str) -> str | None:
    """Read the text of a message chief sent.

    Args:
        db_path: The ``chat.db`` to read.
        guid: The message's guid.

    Returns:
        Its text, or None when no sent message has that guid.
    """
    with open_ro(db_path) as conn:
        row = conn.execute(OWN_TEXT_QUERY, (guid,)).fetchone()
    return None if row is None else text_of(row[0], row[1])


def has_guid(db_path: Path, guid: str, base: int, position: int) -> bool:
    """Report whether a store's poll has already read a message with this guid.

    Synchronous; callers thread it off the loop.

    Args:
        db_path: The ``chat.db`` to read.
        guid: The ``message.guid`` to look for.
        base: Where that store's cursor started; rows at or below it were
            skipped, never read.
        position: That store's saved position, the last row read.

    Returns:
        True when that store already read the message.
    """
    with open_ro(db_path) as conn:
        found = conn.execute(GUID_QUERY, (guid, base, position)).fetchone()
        return found is not None


@dataclass(frozen=True)
class GroupChat:
    """A group in Messages: its display name ("" when unnamed), and its handles."""

    name: str
    handles: tuple[str, ...]


def _decoded(raw: bytes) -> str:
    """Read a text column, whose bytes may not be UTF-8."""
    return raw.decode("utf-8", "replace")


def groups_named(db_path: Path, name: str) -> list[str]:
    """Find the group chats with a display name, ignoring case and spacing.

    Args:
        db_path: The ``chat.db`` to read.
        name: The name.

    Returns:
        Each group's chat identifier once, newest first.

    Raises:
        sqlite3.Error: As for :func:`group_chats`.
    """
    with open_ro(db_path, GROUPS_TIMEOUT) as conn:
        conn.text_factory = _decoded
        rows = conn.execute(NAMED_GROUPS_QUERY).fetchall()
    # Compared here: sqlite ignores case in ASCII letters only.
    wanted = name.casefold().split()
    return list(dict.fromkeys(k for k, n in rows if n.casefold().split() == wanted))


def group_chats(db_path: Path, identifiers: Sequence[str]) -> dict[str, GroupChat]:
    """Read the named and unnamed group chats among the identifiers given.

    A group can have one chat row per service, so one identifier may come back
    from several rows: the first non-empty display name wins, and the people are
    the handles of all of them, each listed once. Bytes that are not UTF-8 read as
    replacement characters.

    Args:
        db_path: The ``chat.db`` to read.
        identifiers: Chat identifiers, as a thread key names them.

    Returns:
        Each group found, keyed by its identifier; one-to-one chats are absent.

    Raises:
        sqlite3.Error: The store cannot be read, or stayed locked for
            ``GROUPS_TIMEOUT`` seconds.
    """
    if not identifiers:
        return {}
    query = GROUPS_QUERY.format(marks=",".join("?" * len(identifiers)))
    with open_ro(db_path, GROUPS_TIMEOUT) as conn:
        conn.text_factory = _decoded
        rows = conn.execute(query, list(identifiers)).fetchall()
    names: dict[str, str] = {}
    people: dict[str, list[str]] = {}
    for identifier, display_name, handle in rows:
        names[identifier] = names.get(identifier) or str(display_name or "")
        listed = people.setdefault(identifier, [])
        if handle is not None and str(handle) not in listed:
            listed.append(str(handle))
    return {
        identifier: GroupChat(names[identifier], tuple(people[identifier]))
        for identifier in names
    }
