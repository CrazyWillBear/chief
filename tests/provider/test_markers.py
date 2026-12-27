"""Turn markers and delivery tags: shown to a model, never stored or delivered."""

import copy
from typing import Any

import pytest

from chief.agent.loop import run_turn
from chief.agent.prompt import DEFAULT_SYSTEM_PROMPT, boot_prompt
from chief.agent.timestamps import tool_message, user_message
from chief.persistence.store import MessageStore
from chief.provider.base import Completion, TextDelta, ToolCall, for_model
from chief.provider.images import HOOK_KEY, INJECTED_KEY, UNSENT_KEY
from chief.provider.markers import (
    MARKERS_NOTE,
    NOT_DELIVERED,
    SENT,
    TURN_END_NOTE,
    strip_tags,
    unstreamed,
)
from chief.subagents import PREAMBLE
from tests.agent.test_loop import DeltaSink, echo_registry
from tests.fakes import FakeProvider, text_turn

CALL = ToolCall(id="c1", name="echo", arguments={"text": "x"})


def transcript() -> list[dict[str, Any]]:
    return [
        {"role": "user", "content": "one"},
        {"role": "assistant", "content": "checking", "tool_calls": [{"id": "c1"}]},
        {"role": "tool", "tool_call_id": "c1", "content": "ok"},
        {"role": "assistant", "content": "done one"},
        {"role": "user", "content": "two"},
        {"role": "assistant", "content": "", "tool_calls": [{"id": "c2"}]},
        {"role": "tool", "tool_call_id": "c2", "content": "ok"},
        {"role": "assistant", "content": "done two"},
    ]


def test_turns_are_numbered_from_each_turn_starting_user_message() -> None:
    sent = for_model(transcript(), marked=True)
    assert sent[0]["content"] == "--- turn 1 ---\none"
    assert sent[4]["content"] == "--- turn 2 ---\ntwo"
    assert sent[2]["content"] == "ok"  # a tool result never starts a turn


def test_injected_and_hook_messages_join_the_running_turn() -> None:
    messages = transcript()
    messages.insert(2, {"role": "user", "content": "wait", INJECTED_KEY: True})
    messages.insert(
        3, {"role": "user", "content": "ctx", INJECTED_KEY: True, HOOK_KEY: 1}
    )
    sent = for_model(messages, marked=True)
    assert [m["content"] for m in sent[2:4]] == ["wait", "ctx"]
    assert sent[6]["content"] == "--- turn 2 ---\ntwo"


def test_a_message_of_content_parts_gets_its_marker_as_a_leading_part() -> None:
    parts = [{"type": "image_url", "image_url": {"url": "data:x"}}]
    sent = for_model([{"role": "user", "content": parts}], marked=True)
    assert sent[0]["content"] == [{"type": "text", "text": "--- turn 1 ---"}, *parts]


def test_not_delivered_only_where_mid_turn_text_is_lost() -> None:
    lost = for_model(transcript(), marked=True, undelivered=True)
    assert lost[1]["content"] == f"{NOT_DELIVERED} checking"
    assert lost[5]["content"] == ""  # nothing to tag
    kept = for_model(transcript(), marked=True, undelivered=False)
    assert kept[1]["content"] == "checking"
    assert NOT_DELIVERED not in str(kept)


def test_sent_ends_every_final_reply_on_every_channel() -> None:
    for undelivered in (True, False):
        sent = for_model(transcript(), marked=True, undelivered=undelivered)
        assert sent[3]["content"] == f"done one\n{SENT}"
        assert sent[7]["content"] == f"done two\n{SENT}"


def test_nothing_is_stored_or_changed_in_place() -> None:
    stored = transcript()
    before = copy.deepcopy(stored)
    for_model(stored, marked=True, undelivered=True)
    assert stored == before


def test_unmarked_for_model_is_unchanged() -> None:
    assert for_model(transcript()) == transcript()


def test_a_copied_tag_is_not_doubled_in_the_request() -> None:
    messages = [
        {"role": "user", "content": "q"},
        {"role": "assistant", "content": f"hi {SENT}"},
    ]
    assert for_model(messages, marked=True)[1]["content"] == f"hi\n{SENT}"


def test_strip_tags_removes_every_chief_tag() -> None:
    assert strip_tags(f"{NOT_DELIVERED} hello {SENT}") == "hello"
    assert strip_tags("plain <b>text</b>") == "plain <b>text</b>"


async def stream_reply(*chunks: str) -> tuple[list[str], list[dict[str, Any]], str]:
    """Run a text-only turn; return the deltas, the transcript and the final text."""
    text = "".join(chunks)
    provider = FakeProvider([[*map(TextDelta, chunks), Completion(text=text)]])
    messages: list[dict[str, Any]] = [user_message("go")]
    sink = DeltaSink()
    result = await run_turn(
        provider=provider,
        model="m",
        messages=messages,
        tools=echo_registry(),
        on_delta=sink,
    )
    return sink.chunks, messages, result.text


@pytest.mark.parametrize("cut", range(len(SENT) + 1))
async def test_a_copied_tag_split_anywhere_never_streams(cut: int) -> None:
    deltas, messages, final = await stream_reply(
        f"hi {SENT[:cut]}", f"{SENT[cut:]} bye"
    )
    assert "".join(deltas) == "hi  bye"
    assert messages[-1]["content"] == final == "hi  bye"


async def test_a_copied_tag_streamed_a_character_at_a_time_never_streams() -> None:
    deltas, messages, final = await stream_reply(*f"done\n{NOT_DELIVERED}")
    assert "".join(deltas) == "done\n"
    assert messages[-1]["content"] == final == "done"


@pytest.mark.parametrize(
    "text",
    [
        "if a < b and c <= d: <div>x</div>",
        "<chief:Sent/> <chief:sent /> <chiefs/> <chief:a/b>",
        "ends on <",
        "ends on <chief",
        "ends on <chief:sent/",
    ],
)
async def test_ordinary_angle_brackets_stream_unchanged(text: str) -> None:
    deltas, messages, final = await stream_reply(*text)
    assert "".join(deltas) == text
    assert messages[-1]["content"] == final == text


async def test_only_a_possible_tag_is_held_back() -> None:
    deltas, _, _ = await stream_reply("hello ", "a <b> c", " x <", "div>", " <chi")
    assert deltas == ["hello ", "a <b> c", " x ", "<div>", " ", "<chi"]


async def test_a_copied_tag_beside_tool_calls_is_cleaned_everywhere() -> None:
    provider = FakeProvider(
        [
            [
                TextDelta(f"on it {SENT}"),
                Completion(text=f"on it {SENT}", tool_calls=(CALL,)),
            ],
            text_turn("ok"),
        ]
    )
    messages: list[dict[str, Any]] = [user_message("go")]
    sink = DeltaSink()
    await run_turn(
        provider=provider,
        model="m",
        messages=messages,
        tools=echo_registry(),
        on_delta=sink,
        undelivered=True,
    )
    assert sink.chunks[0] == "on it "
    assert "".join(sink.chunks) == "on it ok"
    assert messages[1]["content"] == "on it"
    assert provider.calls[1][1]["content"] == f"{NOT_DELIVERED} on it"


def test_an_unsent_reply_is_tagged_not_delivered_and_an_older_one_stays_sent() -> None:
    messages = transcript()
    messages[7][UNSENT_KEY] = True
    sent = for_model(messages, marked=True, undelivered=True)
    assert sent[3]["content"] == f"done one\n{SENT}"
    assert sent[7] == {"role": "assistant", "content": f"{NOT_DELIVERED} done two"}


def test_only_imessage_loses_mid_turn_text() -> None:
    assert unstreamed("imessage")
    assert not unstreamed("web")
    assert not unstreamed(None)


async def test_the_model_request_carries_the_markers_and_the_reply_is_clean() -> None:
    provider = FakeProvider(
        [
            [Completion(text="on it", tool_calls=(CALL,))],
            text_turn(f"{SENT} all done"),
        ]
    )
    messages: list[dict[str, Any]] = [user_message("go")]
    result = await run_turn(
        provider=provider,
        model="m",
        messages=messages,
        tools=echo_registry(),
        on_delta=DeltaSink(),
        undelivered=True,
    )
    second = provider.calls[1]
    assert second[0]["content"].startswith("--- turn 1 ---\n")
    assert second[1]["content"] == f"{NOT_DELIVERED} on it"
    assert result.text == "all done"
    # Stored transcript stays as written.
    assert messages[0]["content"] == "go"
    assert messages[1]["content"] == "on it"
    assert tool_message("c1", "echo: x")["content"] == "echo: x"


async def test_web_gets_no_not_delivered_tag() -> None:
    provider = FakeProvider(
        [[Completion(text="on it", tool_calls=(CALL,))], text_turn("ok")]
    )
    await run_turn(
        provider=provider,
        model="m",
        messages=[user_message("go")],
        tools=echo_registry(),
        on_delta=DeltaSink(),
    )
    assert provider.calls[1][1]["content"] == "on it"


def test_prompts_carry_the_turn_end_line_and_the_marker_note() -> None:
    assert "A reply with no tool calls ends your turn" in DEFAULT_SYSTEM_PROMPT
    assert "unless a tool call in that same message makes it happen" in TURN_END_NOTE
    assert TURN_END_NOTE in PREAMBLE
    assert MARKERS_NOTE in PREAMBLE


async def test_boot_prompt_explains_the_markers(store: MessageStore) -> None:
    assert MARKERS_NOTE in await boot_prompt(store, "")
