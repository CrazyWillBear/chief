"""What a compaction keeps word for word, and how kept tool output is trimmed."""

import json
from typing import Any

from chief.agent.compaction import Compactor
from chief.agent.compaction_keep import (
    NOTE_PREFIX,
    TRIM_MARK,
    split_tail,
    trim_messages,
    trim_text,
)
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


def test_forty_plain_messages_keep_the_last_ten() -> None:
    messages = chat(20)
    kept = split(messages)
    assert kept.tail == messages[-10:]
    assert kept.old == messages[:-10]
    assert kept.pinned is None


def test_five_exchanges_with_two_tool_steps_keep_all_fourteen() -> None:
    messages = [
        *chat(1),
        {"role": "user", "content": "q2"},
        *step(1),
        {"role": "assistant", "content": "a2"},
        *chat(1),
        {"role": "user", "content": "q4"},
        *step(2),
        {"role": "assistant", "content": "a4"},
        *chat(1),
    ]
    assert len(messages) == 14
    assert split(messages) is None  # nothing is old enough to fold


def test_a_long_tool_run_keeps_its_request_the_last_nine_steps_and_the_reply() -> None:
    request = {"role": "user", "content": "do the thing"}
    steps = [m for i in range(30) for m in step(i)]
    final = {"role": "assistant", "content": "done"}
    messages = [request, *steps, final]
    kept = split(messages)
    assert kept.pinned == request
    assert kept.tail == [*steps[-18:], final]
    assert kept.kept == [request, *steps[-18:], final]
    # The tool result the 20-message cap cut in half went with its call.
    assert kept.tail[0]["role"] == "assistant"
    assert kept.old == [*messages[:-19][1:]]


def test_the_tail_never_starts_on_a_tool_result() -> None:
    messages = [
        {"role": "user", "content": "go"},
        *[m for i in range(8) for m in step(i)],
    ]
    for keep_recent in range(1, 12):
        kept = split(messages, keep_recent=keep_recent)
        assert kept.tail == [] or kept.tail[0]["role"] != "tool"


def test_a_synthetic_pair_is_never_split_by_the_cut() -> None:
    """The cut may land on the pair's tool result or on its call: either way
    both halves go to the same side, as for a call the model made."""
    pair = [{**step(1)[0], "synthetic": "approval #1 → approved"}, step(1)[1]]
    messages: list[dict[str, Any]] = [
        {"role": "user", "content": "go"},
        {"role": "assistant", "content": "asked"},
        *pair,
        {"role": "assistant", "content": "noted"},
    ]
    for keep_recent in range(1, 5):
        kept = split(messages, keep_recent=keep_recent)
        if kept is None:
            continue
        assert (pair[0] in kept.tail) == (pair[1] in kept.tail)
        assert (pair[0] in kept.old) == (pair[1] in kept.old)


def test_parallel_results_are_not_split_from_their_call() -> None:
    calls = [
        {"id": name, "type": "function", "function": {"name": "t", "arguments": "{}"}}
        for name in ("a", "b")
    ]
    messages: list[dict[str, Any]] = [
        {"role": "user", "content": "go"},
        {"role": "assistant", "content": None, "tool_calls": calls},
        {"role": "tool", "tool_call_id": "a", "content": "ra"},
        {"role": "tool", "tool_call_id": "b", "content": "rb"},
        {"role": "assistant", "content": "done"},
    ]
    kept = split(messages, keep_recent=2)  # would start on the second result
    assert kept.tail == [messages[-1]]
    assert kept.pinned == messages[0]


def test_keep_recent_is_a_hard_maximum() -> None:
    messages = [
        {"role": "user", "content": "go"},
        *[m for i in range(30) for m in step(i)],
    ]
    kept = split(messages, keep_recent=6)
    assert len(kept.tail) <= 6


def test_the_request_is_pinned_when_the_tail_starts_inside_its_turn() -> None:
    request = {"role": "user", "content": "the request"}
    messages = [
        *chat(5),
        request,
        *step(1),
        *step(2),
        {"role": "assistant", "content": "ok"},
    ]
    kept = split(messages, keep_recent=3)
    assert kept.pinned == request
    assert kept.kept[0] == request


def test_a_tail_that_starts_on_a_user_message_pins_nothing() -> None:
    kept = split(chat(20))
    assert kept.tail[0]["role"] == "user" and kept.pinned is None


def test_an_old_note_is_folded_and_never_kept() -> None:
    note = {"role": "system", "content": "[compacted history summary]\nold"}
    messages = [note, *chat(20)]
    kept = split(messages)
    assert kept.tail == messages[-10:]
    assert kept.old[0] == note


def test_nothing_to_fold_but_the_note_is_nothing_to_compact() -> None:
    note = {"role": "system", "content": "[compacted history summary]\nold"}
    assert split([note, *chat(5)]) is None
    assert split([note]) is None
    assert split([]) is None


def test_a_pinned_request_with_only_the_note_before_it_is_nothing_to_compact() -> None:
    note = {"role": "system", "content": "[compacted history summary]\nold"}
    request = {"role": "user", "content": "go"}
    assert split([note, request, *step(1)]) is None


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
    compacted = await compactor(provider).compact(messages, system="s", force=True)
    assert compacted == [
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
    compacted = await compactor(provider).compact(messages, system="s", force=True)
    assert compacted is not None
    note, pinned, *tail = compacted
    assert note["content"] == NOTE_PREFIX + "note"
    assert pinned == request
    assert len(tail) == 19 and tail[-1] == final
    results = [m for m in tail if m["role"] == "tool"]
    assert len(results) == 9
    assert all(m["content"].count(TRIM_MARK) == 1 for m in results)
    # The stored transcript is the caller's: trimming only touched the copies.
    assert messages[-2]["content"] == "R" * 40_000


async def test_compacting_twice_is_nothing_to_compact() -> None:
    provider = FakeProvider([text_turn("note")])
    first = await compactor(provider).compact(chat(20), system="s", force=True)
    assert first is not None
    assert await compactor(provider).compact(first, system="s", force=True) is None
    assert len(provider.calls) == 1


async def test_a_long_tool_run_twice_is_nothing_to_compact() -> None:
    messages = [
        {"role": "user", "content": "go"},
        *[m for i in range(30) for m in step(i)],
    ]
    provider = FakeProvider([text_turn("note")])
    first = await compactor(provider).compact(messages, system="s", force=True)
    assert first is not None and first[1] == messages[0]
    assert await compactor(provider).compact(first, system="s", force=True) is None


async def test_an_old_note_is_folded_into_the_new_one() -> None:
    provider = FakeProvider([text_turn("newer note")])
    old_note = {"role": "system", "content": NOTE_PREFIX + "older note"}
    messages = [old_note, *chat(20)]
    compacted = await compactor(provider).compact(messages, system="s", force=True)
    assert compacted == [
        {"role": "system", "content": NOTE_PREFIX + "newer note"},
        *messages[-10:],
    ]
    assert "older note" in str(provider.calls[0])
