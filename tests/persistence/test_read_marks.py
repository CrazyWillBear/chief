"""How far the owner has read each chat: a mark on its session row, moved forward."""

import asyncio
import time
from datetime import UTC, datetime
from pathlib import Path

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine

from chief.persistence.db import init_schema, make_engine, make_session_factory
from chief.persistence.store import MessageStore
from chief.provider.images import SENT_AT_KEY
from chief.web.view import has_news


def _said(words: str) -> dict[str, object]:
    return {"role": "assistant", "content": words}


async def _no_marks(engine: AsyncEngine) -> None:
    async with engine.begin() as conn:
        await conn.execute(text("UPDATE sessions SET read_to = NULL"))


async def test_a_database_that_predates_the_mark_gains_it_and_its_chats_read(
    tmp_path: Path,
) -> None:
    engine = make_engine(tmp_path / "old.db")
    async with engine.begin() as conn:
        await conn.execute(
            text(
                "CREATE TABLE sessions (thread_key VARCHAR NOT NULL PRIMARY KEY, "
                "channel VARCHAR NOT NULL, created_at DATETIME NOT NULL)"
            )
        )
        await conn.execute(
            text("INSERT INTO sessions VALUES ('old', 'web', '2026-01-01')")
        )
    await init_schema(engine)
    store = MessageStore(make_session_factory(engine))
    await store.append("old", [_said("from before")])
    assert await store.unseen() == {}
    await engine.dispose()


async def test_a_new_chat_is_unread_from_its_first_message(store: MessageStore) -> None:
    await store.ensure_session("web:new", "web")
    await store.append("web:new", [_said("hello")])
    assert await store.unseen() == {"web:new": [_said("hello")]}


async def test_start_read_marks_keeps_old_chats_read_but_not_their_later_messages(
    store: MessageStore, engine: AsyncEngine
) -> None:
    await store.ensure_session("web:old", "web")
    await store.append("web:old", [_said("before the update")])
    await _no_marks(engine)
    await store.start_read_marks()
    assert await store.unseen() == {}
    await store.append("web:old", [_said("after the update")])
    assert await store.unseen() == {"web:old": [_said("after the update")]}


async def test_start_read_marks_leaves_a_mark_that_is_already_set(
    store: MessageStore,
) -> None:
    await store.ensure_session("web:a", "web")
    await store.append("web:a", [_said("one")])
    await store.set_read_to("web:a", time.time() + 3600)
    await store.start_read_marks()
    await store.append("web:a", [_said("two")])
    assert await store.unseen() == {}


async def test_set_read_to_moves_the_mark_forward_only(store: MessageStore) -> None:
    await store.ensure_session("web:a", "web")
    base = time.time()
    assert await store.set_read_to("web:a", base) is True
    assert await store.set_read_to("web:a", base - 10) is False
    assert await store.set_read_to("web:a", base) is False
    assert await store.set_read_to("web:a", base + 10) is True


async def test_set_read_to_is_ignored_for_a_thread_with_no_row(
    store: MessageStore,
) -> None:
    assert await store.set_read_to("nope", time.time()) is False


async def test_a_null_mark_takes_the_first_time_set(
    store: MessageStore, engine: AsyncEngine
) -> None:
    await store.ensure_session("web:a", "web")
    await _no_marks(engine)
    assert await store.set_read_to("web:a", time.time()) is True


async def test_messages_after_the_mark_are_unseen_and_earlier_ones_are_not(
    store: MessageStore,
) -> None:
    await store.ensure_session("web:a", "web")
    await store.append("web:a", [_said("read")])
    await store.set_read_to("web:a", time.time())
    await store.append("web:a", [_said("unread")])
    assert await store.unseen() == {"web:a": [_said("unread")]}


async def test_unseen_groups_each_chats_newer_messages_in_order(
    store: MessageStore,
) -> None:
    await store.ensure_session("web:a", "web")
    await store.ensure_session("web:b", "web")
    await store.append("web:a", [_said("a1"), _said("a2")])
    await store.append("web:b", [_said("b1")])
    assert await store.unseen() == {
        "web:a": [_said("a1"), _said("a2")],
        "web:b": [_said("b1")],
    }


async def test_a_mark_in_the_future_leaves_nothing_unseen(store: MessageStore) -> None:
    await store.ensure_session("web:a", "web")
    await store.append("web:a", [_said("now")])
    future = datetime.now(UTC).timestamp() + 3600
    await store.set_read_to("web:a", future)
    assert await store.unseen() == {}


async def test_racing_moves_never_take_the_mark_back(store: MessageStore) -> None:
    await store.ensure_session("web:a", "web")
    base = time.time()
    # Moves that land concurrently, in any order: the mark must end at the newest.
    await asyncio.gather(*(store.set_read_to("web:a", base + i) for i in range(20)))
    assert await store.set_read_to("web:a", base + 19) is False


async def test_a_text_is_news_until_the_mark_reaches_its_send(
    store: MessageStore,
) -> None:
    """Its result alone may be newer than the mark, and is stored after the send."""
    await store.ensure_session("web:a", "web")
    sent = time.time() - 60
    result = {"role": "tool", "tool_call_id": "t1", "content": "ok"}
    await store.append("web:a", [{**result, SENT_AT_KEY: sent}])
    await store.set_read_to("web:a", sent - 1)
    assert has_news((await store.unseen())["web:a"])
    await store.set_read_to("web:a", sent)
    assert await store.unseen() == {}


async def test_a_lone_result_that_names_no_send_is_not_news(
    store: MessageStore,
) -> None:
    await store.ensure_session("web:a", "web")
    result = {"role": "tool", "tool_call_id": "t1", "content": "ok"}
    await store.append("web:a", [result])
    assert not has_news((await store.unseen())["web:a"])
