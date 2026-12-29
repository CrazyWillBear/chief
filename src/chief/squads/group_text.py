"""How a squad's group chat reads in a session's transcript.

A post that woke the reader is a ``<group_chat>`` block of its own, under its own
sender label. Posts that did not are context: they share a ``<group_chat_earlier>``
block, whose one label is the lowest of theirs and never the owner's, so nobody's
words read as the owner's. Every post's text has its tags escaped and its lines
indented, so it can neither close a block nor pass for a line chief wrote.
"""

import textwrap
from collections.abc import Mapping, Sequence
from itertools import groupby
from typing import Any

from chief.adapters.base import PEER, SYSTEM
from chief.agent.inbox import mail_message
from chief.agent.reply_reminder import GROUP_CHAT
from chief.agent.timestamps import short_time, user_message
from chief.peers.envelope import body_of, session_label
from chief.persistence.models import PeerMessageRow
from chief.persistence.squads import Squad
from chief.provider.base import SECTION_TAGS, neutralize_tags
from chief.provider.images import GROUP_EARLIER, GROUP_KEY, GROUP_NEW, MAIL_ID_KEY
from chief.squads.mentions import still_mentioned
from chief.squads.text import short_name

_EARLIER = "Earlier messages, for context only:"
_ANSWER = f"Answer with the {GROUP_CHAT} tool. A normal reply is not seen here."
# Another agent's post may need none, and an order to answer would start a loop.
_MAY_ANSWER = f"If it needs an answer, use the {GROUP_CHAT} tool."


def chat_messages(
    squad: Squad,
    reader: str,
    rows: Sequence[PeerMessageRow],
    posts: Mapping[str, bool],
) -> list[dict[str, Any]]:
    """Build the user messages a squad session reads its unread mail as.

    Args:
        squad: The squad as it is now.
        reader: The reading session's thread key.
        rows: Its unread mail and posts, oldest first.
        posts: The ids that are posts, each with whether it woke the reader.

    Returns:
        One message per mail and per post that woke the reader, and one per run of
        other posts, in order. Storing one marks all it holds as read.
    """
    messages: list[dict[str, Any]] = []
    for earlier, run in groupby(rows, lambda row: posts.get(row.id) is False):
        if earlier:
            messages.append(_earlier(squad, list(run)))
            continue
        for row in run:
            new = row.id in posts
            messages.append(_new(squad, reader, row) if new else mail_message(row))
    return messages


def _new(squad: Squad, reader: str, row: PeerMessageRow) -> dict[str, Any]:
    body = body_of(row.text)
    lines = (
        f"In this chat: {', '.join(['the owner', *_roster(squad, reader)])}",
        f"New, from {_author(row)}, {_aimed_at(body, squad, reader)}:",
        textwrap.indent(body, "  ", lambda _: True),
        _MAY_ANSWER if row.sender else _ANSWER,
    )
    text = _block("group_chat", f'squad="{squad.name}" id="{row.id}"', lines)
    return _message(row, text, row.sender_label, GROUP_NEW)


def _earlier(squad: Squad, rows: list[PeerMessageRow]) -> dict[str, Any]:
    last = rows[-1]
    lines = [_EARLIER]
    for row in rows:
        said = f"{_author(row)}, {short_time(row.created_at, last.created_at)}: "
        said += body_of(row.text)
        lines.append("  " + textwrap.indent(said, "    ", lambda _: True).lstrip())
    text = _block("group_chat_earlier", f'squad="{squad.name}"', lines)
    lowest = SYSTEM if any(row.sender_label == SYSTEM for row in rows) else PEER
    return _message(last, text, lowest, GROUP_EARLIER)


def _block(tag: str, attributes: str, lines: Sequence[str]) -> str:
    body = neutralize_tags("\n".join(lines), SECTION_TAGS)
    return f"<{tag} {neutralize_tags(attributes, SECTION_TAGS)}>\n{body}\n</{tag}>"


def _message(row: PeerMessageRow, text: str, label: str, kind: str) -> dict[str, Any]:
    message = user_message(text, row.created_at, sender=label, injected=True)
    return {**message, MAIL_ID_KEY: row.id, GROUP_KEY: kind}


def _roster(squad: Squad, reader: str) -> list[str]:
    names = []
    for key in (squad.leader, *squad.members):
        marks = ["leader"] if key == squad.leader else []
        marks += ["you"] if key == reader else []
        names.append(_name(key) + (f" ({', '.join(marks)})" if marks else ""))
    return names


def _author(row: PeerMessageRow) -> str:
    return _name(row.sender) if row.sender else "the owner"


def _name(thread_key: str) -> str:
    name = " ".join(short_name(thread_key).split())
    # Agents name sessions too, and none may read as the owner.
    return session_label(thread_key) if "owner" in name.casefold() else name


def _aimed_at(body: str, squad: Squad, reader: str) -> str:
    """Say whom a post mentions, the reader first."""
    named = still_mentioned(body, squad)
    if not named:
        return "to the group (no one mentioned, so it came to you as leader)"
    names = ["you"] if reader in named else []
    names += [_name(key) for key in named if key != reader]
    *others, last = names
    return f"mentions {f'{", ".join(others)} and {last}' if others else last}"
