"""Anthropic provider: wire translation, SSE parsing, cost, errors, retry."""

import json
from typing import Any

import httpx
import pytest

from chief.provider.anthropic import AnthropicProvider
from chief.provider.anthropic_wire import PRICES, cost_usd, to_anthropic_request
from chief.provider.base import (
    EMPTY_TURN,
    Completion,
    Progress,
    ProviderError,
    Sampling,
    TextDelta,
    ToolSpec,
    for_model,
)


def sse_body(events: list[dict[str, Any]]) -> str:
    return "".join(
        f"event: {event['type']}\ndata: {json.dumps(event)}\n\n" for event in events
    )


def text_events(
    *parts: str, input_tokens: int = 10, output_tokens: int = 4
) -> list[dict[str, Any]]:
    events: list[dict[str, Any]] = [
        {"type": "message_start", "message": {"usage": {"input_tokens": input_tokens}}},
        {
            "type": "content_block_start",
            "index": 0,
            "content_block": {"type": "text", "text": ""},
        },
    ]
    events += [
        {
            "type": "content_block_delta",
            "index": 0,
            "delta": {"type": "text_delta", "text": part},
        }
        for part in parts
    ]
    events += [
        {"type": "content_block_stop", "index": 0},
        {
            "type": "message_delta",
            "delta": {"stop_reason": "end_turn"},
            "usage": {"output_tokens": output_tokens},
        },
        {"type": "message_stop"},
    ]
    return events


def make_provider(
    events: list[dict[str, Any]],
    requests: list[httpx.Request] | None = None,
    status: int = 200,
) -> AnthropicProvider:
    def handler(request: httpx.Request) -> httpx.Response:
        if requests is not None:
            requests.append(request)
        if status != 200:
            return httpx.Response(status, text='{"error": "nope"}')
        return httpx.Response(
            200, text=sse_body(events), headers={"content-type": "text/event-stream"}
        )

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    return AnthropicProvider("sk-test", client=client)


async def collect(
    provider: AnthropicProvider,
    model: str = "claude-haiku-5-5",
    messages: list[dict[str, Any]] | None = None,
    tools: list[ToolSpec] | None = None,
) -> list[Any]:
    return [
        event
        async for event in provider.stream(
            model=model,
            messages=messages or [{"role": "user", "content": "hi"}],
            tools=tools or [],
        )
    ]


async def test_streams_text_and_prices_known_model() -> None:
    provider = make_provider(
        text_events("Hel", "lo", input_tokens=1_000_000, output_tokens=1_000_000)
    )
    events = await collect(provider, model="claude-sonnet-5-6")
    shown = [e for e in events[:-1] if not isinstance(e, Progress)]
    assert shown == [TextDelta("Hel"), TextDelta("lo")]
    final = events[-1]
    assert isinstance(final, Completion)
    assert final.text == "Hello"
    assert final.usage.prompt_tokens == 1_000_000
    assert final.usage.completion_tokens == 1_000_000
    assert final.usage.cost == pytest.approx(12.0)  # $2 in + $10 out


@pytest.mark.parametrize(
    ("prompt", "cost"), [(100_000, 0.01 + 0.0005), (100_001, 0.05 + 0.0025)]
)
async def test_a_long_prompt_costs_what_the_model_charges_for_one(
    prompt: int, cost: float
) -> None:
    provider = make_provider(text_events("x", input_tokens=prompt, output_tokens=1_000))
    final = (await collect(provider, model="claude-haiku-5-5"))[-1]
    assert final.usage.cost == pytest.approx(cost, rel=1e-4)


async def test_unknown_model_is_budgeted_at_the_top_rate() -> None:
    provider = make_provider(text_events("x", input_tokens=1_000_000, output_tokens=0))
    final = (await collect(provider, model="claude-future-9"))[-1]
    assert final.usage.cost == pytest.approx(max(PRICES.values())[0])


def test_wire_never_sends_empty_assistant_content() -> None:
    messages: list[dict[str, Any]] = [
        {"role": "user", "content": "hi"},
        {"role": "assistant", "content": None},
        {"role": "user", "content": "again"},
    ]
    body = to_anthropic_request("m", messages, [], max_tokens=10)
    assert body["messages"][1] == {"role": "assistant", "content": EMPTY_TURN}


def test_a_notice_after_the_reply_joins_it_in_order() -> None:
    messages: list[dict[str, Any]] = [
        {"role": "user", "content": "hi"},
        {"role": "assistant", "content": "done"},
        {"role": "assistant", "content": "notice"},
        {"role": "user", "content": "next"},
    ]
    body = to_anthropic_request("m", messages, [], max_tokens=10)
    assert [m["role"] for m in body["messages"]] == ["user", "assistant", "user"]
    assert body["messages"][1]["content"] == [
        {"type": "text", "text": "done"},
        {"type": "text", "text": "notice"},
    ]


def test_a_synthetic_call_joins_the_assistant_turn_before_it() -> None:
    call = {
        "id": "approval_1_x",
        "type": "function",
        "function": {"name": "approval_result", "arguments": '{"card": 1}'},
    }
    stored: list[dict[str, Any]] = [
        {"role": "system", "content": "be terse"},
        {"role": "user", "content": "hi"},
        {"role": "assistant", "content": "done"},
        {"role": "assistant", "content": None, "tool_calls": [call], "synthetic": "x"},
        {"role": "tool", "tool_call_id": "approval_1_x", "content": "approved #1"},
    ]
    body = to_anthropic_request("m", for_model(stored), [], max_tokens=10)
    assert [m["role"] for m in body["messages"]] == ["user", "assistant", "user"]
    assert body["messages"][1]["content"] == [
        {"type": "text", "text": "done"},
        {
            "type": "tool_use",
            "id": "approval_1_x",
            "name": "approval_result",
            "input": {"card": 1},
        },
    ]
    assert body["messages"][2]["content"][0]["tool_use_id"] == "approval_1_x"
    assert "synthetic" not in json.dumps(body)


async def test_sends_auth_headers_and_streaming_body() -> None:
    requests: list[httpx.Request] = []
    provider = make_provider(text_events("ok"), requests)
    await collect(provider)
    request = requests[0]
    assert str(request.url) == "https://api.anthropic.com/v1/messages"
    assert request.headers["x-api-key"] == "sk-test"
    assert request.headers["anthropic-version"] == "2023-06-01"
    body = json.loads(request.content)
    assert body["model"] == "claude-haiku-5-5"
    assert body["stream"] is True
    assert body["max_tokens"] > 0
    assert "output_config" not in body


async def test_effort_rides_in_output_config_and_temperature_never_goes() -> None:
    requests: list[httpx.Request] = []
    provider = make_provider(text_events("ok"), requests)
    async for _ in provider.stream(
        model="claude-opus-5-5",
        messages=[{"role": "user", "content": "hi"}],
        tools=[],
        sampling=Sampling(effort="xhigh", temperature=True),
    ):
        pass
    body = json.loads(requests[0].content)
    assert body["output_config"] == {"effort": "xhigh"}
    assert "temperature" not in body


async def test_thinking_blocks_are_not_surfaced_as_text() -> None:
    events: list[dict[str, Any]] = [
        {"type": "message_start", "message": {"usage": {"input_tokens": 3}}},
        {
            "type": "content_block_start",
            "index": 0,
            "content_block": {"type": "thinking", "thinking": ""},
        },
        {
            "type": "content_block_delta",
            "index": 0,
            "delta": {"type": "thinking_delta", "thinking": "secret"},
        },
        {"type": "content_block_stop", "index": 0},
        *text_events("answer")[1:],
    ]
    final = (await collect(make_provider(events)))[-1]
    assert final.text == "answer"


async def test_http_error_raises_provider_error() -> None:
    with pytest.raises(ProviderError, match="Anthropic HTTP 401"):
        await collect(make_provider([], status=401))


async def test_stream_error_event_raises() -> None:
    events = [
        {"type": "error", "error": {"type": "overloaded_error", "message": "busy"}}
    ]
    with pytest.raises(ProviderError, match="overloaded_error"):
        await collect(make_provider(events))


def test_wire_lifts_system_and_translates_tool_round_trip() -> None:
    messages: list[dict[str, Any]] = [
        {"role": "system", "content": "be terse"},
        {"role": "user", "content": "echo hi"},
        {
            "role": "assistant",
            "content": "",
            "tool_calls": [
                {
                    "id": "toolu_1",
                    "type": "function",
                    "function": {"name": "echo", "arguments": '{"text": "hi"}'},
                }
            ],
        },
        {"role": "tool", "tool_call_id": "toolu_1", "content": "hi"},
        {"role": "system", "content": "[summary] earlier stuff"},
    ]
    tools = [ToolSpec("echo", "Echo text.", {"type": "object", "properties": {}})]
    body = to_anthropic_request("claude-haiku-5-5", messages, tools, max_tokens=99)
    assert body["system"] == "be terse\n\n[summary] earlier stuff"
    assert body["messages"] == [
        {"role": "user", "content": "echo hi"},
        {
            "role": "assistant",
            "content": [
                {
                    "type": "tool_use",
                    "id": "toolu_1",
                    "name": "echo",
                    "input": {"text": "hi"},
                }
            ],
        },
        {
            "role": "user",
            "content": [
                {"type": "tool_result", "tool_use_id": "toolu_1", "content": "hi"}
            ],
        },
    ]
    assert body["tools"] == [
        {
            "name": "echo",
            "description": "Echo text.",
            "input_schema": {"type": "object", "properties": {}},
        }
    ]
    assert body["max_tokens"] == 99


def test_wire_merges_parallel_tool_results_into_one_user_turn() -> None:
    messages: list[dict[str, Any]] = [
        {"role": "user", "content": "go"},
        {
            "role": "assistant",
            "content": "on it",
            "tool_calls": [
                {"id": "a", "function": {"name": "x", "arguments": "{}"}},
                {"id": "b", "function": {"name": "y", "arguments": "{}"}},
            ],
        },
        {"role": "tool", "tool_call_id": "a", "content": "1"},
        {"role": "tool", "tool_call_id": "b", "content": "2"},
    ]
    body = to_anthropic_request("m", messages, [], max_tokens=10)
    assert body["messages"][1]["content"][0] == {"type": "text", "text": "on it"}
    assert body["messages"][2] == {
        "role": "user",
        "content": [
            {"type": "tool_result", "tool_use_id": "a", "content": "1"},
            {"type": "tool_result", "tool_use_id": "b", "content": "2"},
        ],
    }
    assert "system" not in body


def test_wire_merges_an_injected_user_message_into_the_result_turn() -> None:
    # A peer message drained mid-turn follows the tool results; the Messages
    # API refuses two consecutive user turns, so it rides in the same one.
    messages: list[dict[str, Any]] = [
        {"role": "user", "content": "go"},
        {
            "role": "assistant",
            "content": None,
            "tool_calls": [{"id": "a", "function": {"name": "x", "arguments": "{}"}}],
        },
        {"role": "tool", "tool_call_id": "a", "content": "1"},
        {"role": "user", "content": "[message m-1] hi"},
        {"role": "user", "content": "[message m-2] again"},
    ]
    body = to_anthropic_request("m", messages, [], max_tokens=10)
    assert len(body["messages"]) == 3
    assert body["messages"][2] == {
        "role": "user",
        "content": [
            {"type": "tool_result", "tool_use_id": "a", "content": "1"},
            {"type": "text", "text": "[message m-1] hi"},
            {"type": "text", "text": "[message m-2] again"},
        ],
    }


def test_wire_merges_a_hook_block_into_the_user_turn() -> None:
    # A pre_turn hook block rides as its own user message just before the
    # user's; the Messages API refuses two user turns in a row, so they merge.
    messages: list[dict[str, Any]] = [
        {"role": "system", "content": "prompt"},
        {"role": "user", "content": "<hook>recall</hook>"},
        {"role": "user", "content": "hi"},
    ]
    body = to_anthropic_request("m", messages, [], max_tokens=10)
    assert body["system"] == "prompt"
    assert body["messages"] == [
        {
            "role": "user",
            "content": [
                {"type": "text", "text": "<hook>recall</hook>"},
                {"type": "text", "text": "hi"},
            ],
        }
    ]


def test_wire_still_hoists_the_prompt_and_compaction_note() -> None:
    messages: list[dict[str, Any]] = [
        {"role": "system", "content": "prompt"},
        {"role": "system", "content": "note"},
        {"role": "user", "content": "earlier"},
        {"role": "assistant", "content": "ok"},
        {"role": "user", "content": "<hook>recall</hook>"},
        {"role": "user", "content": "now"},
    ]
    body = to_anthropic_request("m", messages, [], max_tokens=10)
    assert body["system"] == "prompt\n\nnote"
    assert [t["role"] for t in body["messages"]] == ["user", "assistant", "user"]
    assert body["messages"][2]["content"] == [
        {"type": "text", "text": "<hook>recall</hook>"},
        {"type": "text", "text": "now"},
    ]


def test_a_transcript_that_opens_on_an_assistant_turn_gets_a_user_line_first() -> None:
    # After /clear, an approval outcome is the first thing in the transcript.
    call = {
        "id": "approval_1_x",
        "type": "function",
        "function": {"name": "approval_result", "arguments": '{"card": 1}'},
    }
    stored: list[dict[str, Any]] = [
        {"role": "assistant", "content": None, "tool_calls": [call], "synthetic": "x"},
        {"role": "tool", "tool_call_id": "approval_1_x", "content": "approved #1"},
    ]
    body = to_anthropic_request("m", for_model(stored), [], max_tokens=10)
    assert body["messages"][0]["role"] == "user"
    assert [m["role"] for m in body["messages"]] == ["user", "assistant", "user"]
    assert len(stored) == 2  # the line is added to the request, never stored


async def test_usage_so_far_is_reported_before_the_reply_is_whole() -> None:
    cut = text_events("hel", input_tokens=10, output_tokens=4)[:3]
    seen = []
    with pytest.raises(ProviderError):
        async for event in make_provider(cut).stream(
            model="claude-haiku-5-5", messages=[], tools=[]
        ):
            seen.append(event)

    [so_far] = [e.usage for e in seen if isinstance(e, Progress) and e.usage]
    assert so_far.prompt_tokens == 10
    assert so_far.cost == cost_usd("claude-haiku-5-5", 10, 0) > 0
