"""What a chat's shell may ask of the stored messages: list, search and read chats.

The database itself is hidden from the shell. Its questions come over the shell's own
line (``chief.tools.shell.line``), so the asking chat is known, and it is told of other
chats only while its permissions say so. Each read is short: a query left open would
hold up the daemon's own saves.
"""

from datetime import UTC, datetime
from time import monotonic
from typing import Any

from sqlalchemy import and_, func, select

from chief.permissions import ReadsAll
from chief.persistence.db import SessionFactory
from chief.persistence.models import MessageRow, SessionRow
from chief.persistence.store import MODEL_VIEW
from chief.provider.base import SENDER_KEY
from chief.provider.images import HOOK_KEY

#: Messages read at a time, and how long one search goes on before it says where it is.
_CHUNK = 100
_SEARCH_SECONDS = 5.0
#: The most messages one answer holds, and the most characters of each.
MOST = 100
_SNIPPET = 300
_TEXT = 4000


class BadQuestion(ValueError):
    """A question that can't be answered; the text says why, to the one asking."""


class ChatHistory:
    """Answers the questions; see the module docstring."""

    def __init__(self, factory: SessionFactory, reads_all: ReadsAll) -> None:
        """Set up the answerer.

        Args:
            factory: Opens database sessions.
            reads_all: Asked again for every question, so a change counts at once.
        """
        self._factory = factory
        self._reads_all = reads_all

    async def answer(self, thread: str, ask: dict[str, Any]) -> dict[str, Any]:
        """Answer one question from a chat's shell.

        Args:
            thread: The chat whose shell asks.
            ask: ``query`` (``chats``, ``search`` or ``read``) and its arguments.

        Returns:
            The answer, or ``error`` saying why there is none.
        """
        reads_all = await self._reads_all(thread)
        if reads_all is None:
            return {"error": "only a chat's own shell can ask for messages"}
        queries = {"chats": self._chats, "search": self._search, "read": self._read}
        query = queries.get(str(ask.get("query")))
        if query is None:
            return {"error": f"no such query; there are {', '.join(queries)}"}
        try:
            return await query(ask, None if reads_all else thread)
        except BadQuestion as error:
            return {"error": str(error)}

    async def _chats(self, ask: dict[str, Any], only: str | None) -> dict[str, Any]:
        """List the chats, the last used first."""
        last = func.max(MessageRow.created_at)
        query = (
            select(
                SessionRow.thread_key,
                SessionRow.channel,
                func.count(MessageRow.id),
                last,
            )
            .outerjoin(
                MessageRow,
                and_(MessageRow.thread_key == SessionRow.thread_key, MODEL_VIEW),
            )
            .group_by(SessionRow.thread_key)
            .order_by(last.desc())
        )
        if only is not None:
            query = query.where(SessionRow.thread_key == only)
        async with self._factory() as db:
            rows = (await db.execute(query)).all()
        return {
            "chats": [
                {"chat": key, "channel": channel, "messages": count, "last": _iso(at)}
                for key, channel, count, at in rows
            ]
        }

    async def _search(self, ask: dict[str, Any], only: str | None) -> dict[str, Any]:
        """Find the messages holding every word, the newest first."""
        words = str(ask.get("words") or "").casefold().split()
        if not words:
            raise BadQuestion("search needs words to look for")
        chat, limit = _chat(ask, only), _limit(ask, 20)
        since, until = _time(ask, "since"), _time(ask, "until")
        query = select(MessageRow).where(MODEL_VIEW)
        query = query.order_by(MessageRow.id.desc()).limit(_CHUNK)
        if chat is not None:
            query = query.where(MessageRow.thread_key == chat)
        if since is not None:
            query = query.where(MessageRow.created_at >= since)
        if until is not None:
            query = query.where(MessageRow.created_at < until)
        found: list[dict[str, Any]] = []
        started, before = monotonic(), _number(ask, "before")
        while True:
            page = query if before is None else query.where(MessageRow.id < before)
            async with self._factory() as db:
                rows = list(await db.scalars(page))
            for row in rows:
                before = row.id
                text = message_text(row.message)
                folded = text.casefold()
                if all(word in folded for word in words):
                    found.append(_shown(row, _around(text, folded.find(words[0]))))
                    if len(found) == limit:
                        return {"messages": found, "more_before": before}
            if len(rows) < _CHUNK:
                return {"messages": found}
            if monotonic() - started > _SEARCH_SECONDS:
                return {"messages": found, "more_before": before}

    async def _read(self, ask: dict[str, Any], only: str | None) -> dict[str, Any]:
        """Read one chat: its end, or up to or around one message."""
        chat, limit = _chat(ask, only), _limit(ask, 30)
        if chat is None:
            raise BadQuestion("read needs a chat; the chats query lists them")
        before, around = _number(ask, "before"), _number(ask, "around")
        query = select(MessageRow).where(MessageRow.thread_key == chat, MODEL_VIEW)
        back = query.order_by(MessageRow.id.desc())
        async with self._factory() as db:
            if around is not None:
                half = limit // 2
                rows = list(
                    await db.scalars(back.where(MessageRow.id < around).limit(half))
                )[::-1]
                ahead = query.where(MessageRow.id >= around).order_by(MessageRow.id)
                rows += await db.scalars(ahead.limit(limit - half))
            else:
                if before is not None:
                    back = back.where(MessageRow.id < before)
                rows = list(await db.scalars(back.limit(limit)))[::-1]
        shown = ((row, message_text(row.message)) for row in rows)
        answer: dict[str, Any] = {
            "messages": [_shown(row, _cut(text)) for row, text in shown if text]
        }
        if rows:
            answer["more_before"] = rows[0].id
        return answer


def message_text(message: dict[str, Any]) -> str:
    """Return what a stored message says, its tool calls included.

    Args:
        message: The wire message; context a hook added counts as saying nothing.
    """
    if message.get(HOOK_KEY) or message.get("role") == "system":
        return ""
    content = message.get("content")
    if isinstance(content, list):
        content = "\n".join(
            str(part.get("text"))
            for part in content
            if isinstance(part, dict) and part.get("type") == "text"
        )
    parts = [content] if isinstance(content, str) and content.strip() else []
    for call in message.get("tool_calls") or ():
        function = call.get("function") or {}
        parts.append(f"[{function.get('name')} {function.get('arguments')}]")
    return "\n".join(parts)


def _shown(row: MessageRow, text: str) -> dict[str, Any]:
    role = row.message.get("role")
    who = row.message.get(SENDER_KEY) or "someone" if role == "user" else role
    return {
        "id": row.id,
        "chat": row.thread_key,
        "at": _iso(row.created_at),
        "who": "chief" if who == "assistant" else who,
        "text": text,
    }


def _iso(at: datetime | None) -> str | None:
    # SQLite drops the zone; the column holds UTC.
    return None if at is None else at.replace(tzinfo=UTC).isoformat(timespec="seconds")


def _cut(text: str) -> str:
    left = len(text) - _TEXT
    return text if left <= 0 else f"{text[:_TEXT]} [{left} more characters]"


def _around(text: str, at: int) -> str:
    """The part of a text around a place in it, on one line."""
    start = max(0, at - _SNIPPET // 3)
    part = " ".join(text[start : start + _SNIPPET].split())
    end = "…" if start + _SNIPPET < len(text) else ""
    return f"{'…' if start else ''}{part}{end}"


def _chat(ask: dict[str, Any], only: str | None) -> str | None:
    """The chat asked about, held to the one the asker may read."""
    chat = ask.get("chat")
    if only is None:
        return None if chat is None else str(chat)
    if chat not in (None, only):
        raise BadQuestion(
            f"this chat may read only its own messages ({only}); the owner can change "
            "that in its settings"
        )
    return only


def _number(ask: dict[str, Any], key: str) -> int | None:
    value = ask.get(key)
    # SQLite's integers end at 64 bits.
    if value is not None and (type(value) is not int or not 0 <= value < 1 << 63):
        raise BadQuestion(f"{key} must be a message id")
    return value


def _limit(ask: dict[str, Any], default: int) -> int:
    limit = ask.get("limit", default)
    if type(limit) is not int or not 1 <= limit <= MOST:
        raise BadQuestion(f"limit must be a whole number from 1 to {MOST}")
    return limit


def _time(ask: dict[str, Any], key: str) -> datetime | None:
    """A time as the column stores it; without a zone it is this machine's."""
    value = ask.get(key)
    if value is None:
        return None
    try:
        return datetime.fromisoformat(str(value)).astimezone(UTC)
    except (ValueError, OverflowError):
        raise BadQuestion(f"{key} must be a date or time like 2026-12-30") from None
