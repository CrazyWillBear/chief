"""What a compaction keeps word for word, and how kept tool output is trimmed."""

import itertools
import json
from typing import Any

import pytest

from chief.agent.compaction import Compactor
from chief.agent.compaction_keep import (
    TRIM_MARK,
    split_tail,
    trim_messages,
    trim_text,
)
from chief.provider.base import NOTE_PREFIX
from tests.agent.test_compaction import FixedWindow, chat
from tests.fakes import FakeProvider, text_turn

KEEP_CHAT = 10
KEEP_RECENT = 20


def step(i: int, result: str = "ok", arguments: str = "{}") -> list[dict[str, Any]]:
    """One tool step: the assistant's call and the tool's result."""
    call = {
        "id": f"c{i}",
        "type": "function",
        "function": {"name": "t", "arguments": arguments},
    }
    return [
        {"role": "assistant", "content": None, "tool_calls": [call]},
        {"role": "tool", "tool_call_id": f"c{i}", "content": result},
    ]


def split(messages: list[dict[str, Any]], *, keep_recent: int = KEEP_RECENT) -> Any:
    return split_tail(messages, keep_chat=KEEP_CHAT, keep_recent=keep_recent)


def test_a_long_tool_run_keeps_its_request_the_last_nine_steps_and_the_reply() -> None:
    request = {"role": "user", "content": "do the thing"}
    steps = [m for i in range(30) for m in step(i)]
    final = {"role": "assistant", "content": "done"}
    messages = [request, *steps, final]
    kept = split(messages)
    assert kept.pinned == [request]
    assert kept.tail == [*steps[-18:], final]
    assert kept.kept == [request, *steps[-18:], final]
    # The tool result the 20-message cap cut in half went with its call.
    assert kept.tail[0]["role"] == "assistant"
    assert kept.old == [*messages[:-19][1:]]


def note() -> dict[str, Any]:
    return {"role": "system", "content": NOTE_PREFIX + "earlier"}


def _turns() -> list[list[dict[str, Any]]]:
    """The message runs a transcript is built from, each valid on its own."""
    calls = [step(7)[0]["tool_calls"][0], step(8)[0]["tool_calls"][0]]
    parallel = {"role": "assistant", "content": None, "tool_calls": calls}
    answer = {"role": "assistant", "content": "done"}
    ask = {"role": "user", "content": "go"}
    return [
        [ask, answer],
        [ask, *step(1), *step(2), answer],
        [ask, parallel, step(7)[1], step(8)[1], answer],
        [{**step(3)[0], "synthetic": "approval #1"}, step(3)[1], answer],
        [ask, *step(4)],  # died or ended in silence after the tool ran
    ]


@pytest.mark.parametrize("keep_chat", [1, 3, 10])
@pytest.mark.parametrize("keep_recent", [1, 2, 3, 5, 20])
def test_every_split_keeps_the_transcript_whole(
    keep_chat: int, keep_recent: int
) -> None:
    note = {"role": "system", "content": NOTE_PREFIX + "old"}
    shapes = [s for n in range(4) for s in itertools.product(_turns(), repeat=n)]
    for shape, head in itertools.product(shapes, ([], [note])):
        # A number on each message tells equal ones apart.
        body = [m for turn in shape for m in turn]
        messages = [{**m, "n": n} for n, m in enumerate([*head, *body])]
        kept = split_tail(messages, keep_chat=keep_chat, keep_recent=keep_recent)
        chats = [m for m in messages if m["role"] == "user" or m["content"] == "done"]
        fits = len(chats) < keep_chat and len(body) <= keep_recent
        if kept is None:
            # Allowed only when there is little to fold: at most the note, the
            # pinned request and results whose call the cap cut off.
            assert fits or len(body) <= keep_recent + 1, messages
            continue
        assert not fits, "folded a transcript that fits"
        # Nothing is lost, repeated or moved.
        assert sorted([*kept.old, *kept.kept], key=lambda m: m["n"]) == messages
        assert [m["n"] for m in kept.old] == sorted(m["n"] for m in kept.old)
        assert kept.tail == messages[len(messages) - len(kept.tail) :]
        assert len(kept.tail) <= keep_recent
        assert len([m for m in kept.tail if m in chats]) <= keep_chat
        assert not head or kept.old[0]["n"] == 0
        # Every call stays on the same side as its results.
        for side in (kept.old, kept.tail):
            called = [c["id"] for m in side for c in m.get("tool_calls") or ()]
            assert called == [m["tool_call_id"] for m in side if m["role"] == "tool"]
        # A tail that opens inside a turn has the request it is working on.
        if kept.tail and kept.tail[0]["role"] != "user":
            asks = [m for m in messages[: -len(kept.tail)] if m["role"] == "user"]
            assert kept.pinned == asks[-1:]
        else:
            assert kept.pinned == []


def test_trim_text_keeps_both_ends_and_marks_the_cut() -> None:
    text = "A" * 4000 + "M" * 24000 + "Z" * 4000
    trimmed = trim_text(text, 1000)  # 1000 tokens = 4000 chars: 2000 each end
    assert trimmed == "A" * 2000 + TRIM_MARK + "Z" * 2000


def test_trim_text_leaves_text_within_budget_and_never_lengthens() -> None:
    assert trim_text("x" * 4000, 1000) == "x" * 4000
    barely_over = "x" * (4000 + len(TRIM_MARK))
    assert trim_text(barely_over, 1000) == barely_over


def test_a_big_tool_result_keeps_roughly_500_tokens_at_each_end() -> None:
    result = "H" * 2000 + "m" * 28000 + "T" * 2000  # 8,000 tokens
    [trimmed] = trim_messages([step(1, result)[1]], 1000)
    assert trimmed["content"].startswith("H" * 2000 + TRIM_MARK)
    assert trimmed["content"].endswith(TRIM_MARK + "T" * 2000)
    assert len(trimmed["content"]) == 4000 + len(TRIM_MARK)
    assert trimmed["tool_call_id"] == "c1"


def test_trimming_never_mutates_the_stored_messages() -> None:
    big = step(1, "x" * 40_000, json.dumps({"text": "y" * 40_000}))
    before = json.dumps(big)
    trim_messages(big, 1000)
    assert json.dumps(big) == before


def test_trimmed_tool_call_arguments_are_still_valid_json() -> None:
    arguments = json.dumps({"path": "a.txt", "content": "x" * 30_000, "mode": 3})
    [call_message, _] = step(1, "ok", arguments)
    [trimmed] = trim_messages([call_message], 1000)
    parsed = json.loads(trimmed["tool_calls"][0]["function"]["arguments"])
    assert parsed["path"] == "a.txt" and parsed["mode"] == 3
    assert TRIM_MARK in parsed["content"] and len(parsed["content"]) < 5000


def test_nested_string_arguments_are_trimmed_too() -> None:
    arguments = json.dumps({"edits": [{"old": "a", "new": "n" * 30_000}]})
    [trimmed] = trim_messages([step(1, "ok", arguments)[0]], 1000)
    parsed = json.loads(trimmed["tool_calls"][0]["function"]["arguments"])
    assert parsed["edits"][0]["old"] == "a"
    assert TRIM_MARK in parsed["edits"][0]["new"]


def test_arguments_that_are_not_a_json_object_are_trimmed_as_text() -> None:
    raw = '{"content": "' + "z" * 30_000  # cut off mid-string: not parseable
    [trimmed] = trim_messages([step(1, "ok", raw)[0]], 1000)
    out = trimmed["tool_calls"][0]["function"]["arguments"]
    assert out.startswith(raw[:2000]) and TRIM_MARK in out and len(out) < 5000


def test_small_arguments_pass_through_untouched() -> None:
    arguments = '{"a":   1}'  # odd spacing survives: it is not re-serialized
    [trimmed] = trim_messages([step(1, "ok", arguments)[0]], 1000)
    assert trimmed["tool_calls"][0]["function"]["arguments"] == arguments


def test_user_messages_and_non_text_content_are_never_trimmed() -> None:
    user = {"role": "user", "content": "u" * 40_000}
    parts = [{"type": "text", "text": "t" * 40_000}]
    tool = {"role": "tool", "tool_call_id": "c", "content": parts}
    assert trim_messages([user, tool], 1000) == [user, tool]


def test_a_call_without_a_function_is_left_alone() -> None:
    odd = {"role": "assistant", "content": None, "tool_calls": [{"id": "c"}]}
    assert trim_messages([odd], 1000) == [odd]


def compactor(provider: FakeProvider) -> Compactor:
    """A compactor on the shipped keep-rules; only ``force`` makes it compact."""
    return Compactor(provider, "m", FixedWindow(10_000_000))


async def test_a_compaction_keeps_the_last_ten_chat_messages_by_default() -> None:
    provider = FakeProvider([text_turn("note")])
    messages = chat(20)
    shortened = await compactor(provider).compact(messages, system="s", force=True)
    assert shortened is not None
    assert shortened.messages == [
        {"role": "system", "content": NOTE_PREFIX + "note"},
        *messages[-10:],
    ]


async def test_nothing_old_enough_to_fold_is_left_alone() -> None:
    provider = FakeProvider([])
    assert await compactor(provider).compact(chat(5), system="s", force=True) is None
    assert provider.calls == []


async def test_a_tool_run_keeps_the_request_and_trims_what_it_keeps() -> None:
    request = {"role": "user", "content": "migrate the thing"}
    steps = [m for i in range(30) for m in step(i, "R" * 40_000)]
    final = {"role": "assistant", "content": "migrated"}
    messages = [*chat(2), request, *steps, final]
    provider = FakeProvider([text_turn("note")])
    shortened = await compactor(provider).compact(messages, system="s", force=True)
    assert shortened is not None
    note, pinned, *tail = shortened.messages
    assert note["content"] == NOTE_PREFIX + "note"
    assert pinned == request
    assert len(tail) == 19 and tail[-1] == final
    results = [m for m in tail if m["role"] == "tool"]
    assert len(results) == 9
    assert all(m["content"].count(TRIM_MARK) == 1 for m in results)
    # The stored transcript is the caller's: trimming only touched the copies.
    assert messages[-2]["content"] == "R" * 40_000


async def test_a_shortening_says_how_many_of_its_messages_are_the_kept_tail() -> None:
    request = {"role": "user", "content": "migrate the thing"}
    steps = [m for i in range(30) for m in step(i)]
    messages = [*chat(2), request, *steps, {"role": "assistant", "content": "done"}]
    provider = FakeProvider([text_turn("note")])
    shortened = await compactor(provider).compact(messages, system="s", force=True)
    assert shortened is not None
    assert shortened.tail == 19
    assert len(shortened.messages) == 2 + shortened.tail


async def test_compacting_twice_is_nothing_to_compact() -> None:
    provider = FakeProvider([text_turn("note")])
    first = await compactor(provider).compact(chat(20), system="s", force=True)
    assert first is not None
    again = await compactor(provider).compact(first.messages, system="s", force=True)
    assert again is None
    assert len(provider.calls) == 1


async def test_a_long_tool_run_twice_is_nothing_to_compact() -> None:
    messages = [
        {"role": "user", "content": "go"},
        *[m for i in range(30) for m in step(i)],
    ]
    provider = FakeProvider([text_turn("note")])
    first = await compactor(provider).compact(messages, system="s", force=True)
    assert first is not None and first.messages[1] == messages[0]
    again = await compactor(provider).compact(first.messages, system="s", force=True)
    assert again is None


async def test_an_old_note_is_folded_into_the_new_one() -> None:
    provider = FakeProvider([text_turn("newer note")])
    old_note = {"role": "system", "content": NOTE_PREFIX + "older note"}
    messages = [old_note, *chat(20)]
    shortened = await compactor(provider).compact(messages, system="s", force=True)
    assert shortened is not None
    assert shortened.messages == [
        {"role": "system", "content": NOTE_PREFIX + "newer note"},
        *messages[-10:],
    ]
    assert "older note" in str(provider.calls[0])


def keep_steps(messages: list[dict[str, Any]], *, keep_recent: int) -> Any:
    return split_tail(
        messages, keep_chat=KEEP_CHAT, keep_recent=keep_recent, keep_steps=True
    )


def test_keeping_steps_keeps_every_request_word_for_word() -> None:
    task = {"role": "user", "content": "the task"}
    more = {"role": "user", "content": "and also"}
    early = [m for i in range(5) for m in step(i)]
    late = [m for i in range(5, 10) for m in step(i)]
    messages = [note(), task, *early, more, *late]
    kept = keep_steps(messages, keep_recent=4)
    assert kept.kept == [task, more, *late[-4:]]
    assert kept.old == [note(), *early, *late[:-4]]


def test_keeping_steps_keeps_the_newest_step_whole_past_the_cap() -> None:
    task = {"role": "user", "content": "the task"}
    calls = [step(i)[0]["tool_calls"][0] for i in range(1, 6)]
    batch = [
        {"role": "assistant", "content": None, "tool_calls": calls},
        *(step(i)[1] for i in range(1, 6)),
    ]
    kept = keep_steps([task, *step(0), *batch], keep_recent=3)
    assert kept.kept == [task, *batch]


def test_keeping_steps_has_nothing_to_fold_in_a_run_of_requests() -> None:
    asks = [{"role": "user", "content": "a"}, {"role": "user", "content": "b"}]
    assert keep_steps([note(), *asks, *step(0)], keep_recent=4) is None
