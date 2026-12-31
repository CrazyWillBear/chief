"""What a chat's shell is told of the stored messages, over a real database."""

from datetime import UTC, datetime
from typing import Any

import pytest
from sqlalchemy.ext.asyncio import AsyncEngine

from chief import chat_history
from chief.chat_history import ChatHistory
from chief.persistence.db import make_session_factory
from chief.persistence.models import MessageRow
from chief.persistence.store import MessageStore
from chief.provider.base import NOTE_PREFIX

ME, OTHER = "web:me", "+15550000001"


def said(text: str, sender: str = "owner") -> dict[str, Any]:
    return {"role": "user", "content": text, "sender": sender}


@pytest.fixture
async def filled(engine: AsyncEngine, store: MessageStore) -> AsyncEngine:
    await store.ensure_session(ME, "web")
    await store.ensure_session(OTHER, "imessage")
    call = {"id": "c", "function": {"name": "shell", "arguments": '{"command":"ls"}'}}
    await store.append(
        ME,
        [
            said("Where is the Café bill?"),
            {"role": "assistant", "content": "Looking.", "tool_calls": [call]},
            {"role": "tool", "tool_call_id": "c", "content": "bill.pdf"},
            said("a note a hook added about the bill") | {"hook": "memory"},
            {"role": "assistant", "content": "The café bill is bill.pdf."},
        ],
    )
    await store.append(OTHER, [{"role": "user", "content": "secret café plan"}])
    return engine


def history(engine: AsyncEngine, reads_all: bool | None) -> ChatHistory:
    async def scope(thread: str) -> bool | None:
        return reads_all

    return ChatHistory(make_session_factory(engine), scope)


async def ask(engine: AsyncEngine, reads_all: bool | None, **asked: Any) -> Any:
    return await history(engine, reads_all).answer(ME, asked)


def texts(answer: dict[str, Any]) -> list[str]:
    return [message["text"] for message in answer["messages"]]


async def test_a_chat_that_reads_all_sees_every_chat(filled: AsyncEngine) -> None:
    listed = await ask(filled, True, query="chats")
    assert {(c["chat"], c["channel"], c["messages"]) for c in listed["chats"]} == {
        (ME, "web", 5),
        (OTHER, "imessage", 1),
    }
    found = await ask(filled, True, query="search", words="CAFÉ")
    assert [m["chat"] for m in found["messages"]] == [OTHER, ME, ME]
    assert texts(await ask(filled, True, query="read", chat=OTHER)) == [
        "secret café plan"
    ]


@pytest.mark.parametrize(
    "asked",
    [
        {"query": "search", "words": "secret", "chat": OTHER},
        {"query": "read", "chat": OTHER},
        {"query": "read", "chat": OTHER, "around": 6},
        {"query": "read", "chat": [OTHER]},
        {"query": "read", "chat": ""},
    ],
)
async def test_a_chat_held_to_its_own_is_refused_another(
    filled: AsyncEngine, asked: dict[str, Any]
) -> None:
    answer = await ask(filled, False, **asked)
    assert set(answer) == {"error"} and "only its own" in answer["error"]


async def test_a_chat_held_to_its_own_finds_nothing_of_another(
    filled: AsyncEngine,
) -> None:
    listed = await ask(filled, False, query="chats")
    assert [chat["chat"] for chat in listed["chats"]] == [ME]
    assert texts(await ask(filled, False, query="search", words="secret")) == []
    found = await ask(filled, False, query="search", words="café bill")
    assert {message["chat"] for message in found["messages"]} == {ME}
    # Ids run over all chats, so a page may start at another chat's message.
    for place in ({"around": 6}, {"before": 7}):
        read = await ask(filled, False, query="read", **place)
        assert {message["chat"] for message in read["messages"]} <= {ME}


async def test_a_shell_of_no_chat_is_told_nothing(filled: AsyncEngine) -> None:
    for query in ("chats", "search", "read"):
        answer = await ask(filled, None, query=query, words="café", chat=ME)
        assert set(answer) == {"error"}


async def test_reading_shows_who_said_what_without_hook_notes(
    filled: AsyncEngine,
) -> None:
    read = await ask(filled, False, query="read")
    assert [(m["who"], m["text"]) for m in read["messages"]] == [
        ("owner", "Where is the Café bill?"),
        ("chief", 'Looking.\n[shell {"command":"ls"}]'),
        ("tool", "bill.pdf"),
        ("chief", "The café bill is bill.pdf."),
    ]


async def test_pages_join_up_without_gaps(filled: AsyncEngine) -> None:
    seen: list[int] = []
    place: dict[str, int] = {}
    while page := (answer := await ask(filled, False, query="read", limit=2, **place))[
        "messages"
    ]:
        seen = [message["id"] for message in page] + seen
        place = {"before": answer["more_before"]}
    assert seen == [1, 2, 3, 5]
    first = await ask(filled, True, query="search", words="café", limit=1)
    rest = await ask(
        filled, True, query="search", words="café", before=first["more_before"]
    )
    assert [m["id"] for m in first["messages"] + rest["messages"]] == [6, 5, 1]


async def test_a_search_covers_many_pages_and_stops_when_it_takes_long(
    filled: AsyncEngine, store: MessageStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    await store.append(ME, [said(f"filler {n}") for n in range(250)])
    found = await ask(filled, False, query="search", words="where café")
    assert [message["id"] for message in found["messages"]] == [1]
    assert "more_before" not in found
    monkeypatch.setattr(chat_history, "_SEARCH_SECONDS", -1)
    cut = await ask(filled, False, query="search", words="where café")
    assert cut["messages"] == [] and cut["more_before"] > 1


async def test_a_search_between_two_times(filled: AsyncEngine) -> None:
    async with make_session_factory(filled)() as db:
        row = await db.get(MessageRow, 1)
        assert row is not None
        row.created_at = datetime(2026, 1, 5, 12, tzinfo=UTC)
        await db.commit()
    old = {"query": "search", "words": "café", "until": "2026-02-01"}
    assert [m["id"] for m in (await ask(filled, False, **old))["messages"]] == [1]
    new = {"query": "search", "words": "café", "since": "2026-02-01"}
    assert [m["id"] for m in (await ask(filled, False, **new))["messages"]] == [5]


@pytest.mark.parametrize(
    ("asked", "told"),
    [
        ({}, "no such query"),
        ({"query": "SELECT * FROM messages"}, "no such query"),
        ({"query": ["read"]}, "no such query"),
        ({"query": "search"}, "needs words"),
        ({"query": "read", "chat": None}, "needs a chat"),
        ({"query": "read", "chat": ME, "limit": 1000}, "limit must"),
        ({"query": "read", "chat": ME, "limit": True}, "limit must"),
        ({"query": "read", "chat": ME, "before": "1 OR 1=1"}, "message id"),
        ({"query": "read", "chat": ME, "around": 1 << 70}, "message id"),
        ({"query": "search", "words": "x", "since": "soon"}, "date or time"),
        ({"query": "search", "words": "x", "since": "0001-01-01"}, None),
    ],
)
async def test_a_bad_question_says_what_is_wrong(
    filled: AsyncEngine, asked: dict[str, Any], told: str | None
) -> None:
    answer = await ask(filled, True, **asked)
    assert told is None or (set(answer) == {"error"} and told in answer["error"])


async def test_long_texts_are_cut(filled: AsyncEngine, store: MessageStore) -> None:
    await store.append(ME, [said("x" * 9000 + " needle " + "y" * 9000)])
    found = (await ask(filled, False, query="search", words="needle"))["messages"][0]
    assert "needle" in found["text"] and len(found["text"]) < 320
    read = (await ask(filled, False, query="read", limit=1))["messages"][0]
    assert "14008 more characters" in read["text"]


async def test_a_shortened_chat_shows_its_older_messages_once(
    filled: AsyncEngine, store: MessageStore
) -> None:
    kept = await store.load(ME)
    note = {"role": "system", "content": f"{NOTE_PREFIX}a bill was found"}
    # The first message is folded, and its copy pinned for the model.
    await store.shorten(ME, [note, kept[0], kept[-1]], tail=1)

    listed = await ask(filled, False, query="chats")
    assert [c["messages"] for c in listed["chats"]] == [6]  # the five and the note
    found = await ask(filled, False, query="search", words="bill")
    assert texts(found) == [  # nobody said the note
        "The café bill is bill.pdf.",
        "bill.pdf",
        "Where is the Café bill?",
    ]
    everything = [
        "Where is the Café bill?",
        'Looking.\n[shell {"command":"ls"}]',
        "bill.pdf",
        "The café bill is bill.pdf.",
    ]
    assert texts(await ask(filled, False, query="read", chat=ME)) == everything
    oldest = found["messages"][-1]["id"]
    around = await ask(filled, False, query="read", around=oldest, limit=4)
    assert texts(around) == everything[:2]


async def test_a_trimmed_message_is_found_in_full(
    filled: AsyncEngine, store: MessageStore
) -> None:
    note = {"role": "system", "content": f"{NOTE_PREFIX}a bill was found"}
    cut = {"role": "assistant", "content": "The bill."}
    await store.shorten(ME, [note, cut], tail=1)

    read = texts(await ask(filled, False, query="read", chat=ME))
    assert read[-1] == "The café bill is bill.pdf." and "The bill." not in read
    found = texts(await ask(filled, False, query="search", words="café"))
    assert found == ["The café bill is bill.pdf.", "Where is the Café bill?"]
    assert await store.load(ME) == [note, cut]


async def test_older_messages_of_another_chat_need_a_chat_that_reads_all(
    filled: AsyncEngine, store: MessageStore
) -> None:
    await store.shorten(OTHER, [{"role": "system", "content": NOTE_PREFIX}], tail=0)

    found = await ask(filled, True, query="search", words="secret")
    assert texts(found) == ["secret café plan"]
    assert texts(await ask(filled, True, query="read", chat=OTHER)) == texts(found)
    assert texts(await ask(filled, False, query="search", words="secret")) == []
    refused = await ask(filled, False, query="read", chat=OTHER)
    assert set(refused) == {"error"}
    beside = await ask(filled, False, query="read", around=found["messages"][0]["id"])
    assert {message["chat"] for message in beside["messages"]} == {ME}
