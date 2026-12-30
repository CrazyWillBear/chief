"""How both HTTP backends read a stream that arrives in awkward pieces or drops."""

import json
from collections.abc import AsyncIterator, Callable
from typing import Any

import httpx
import pytest

from chief.provider.anthropic import AnthropicProvider
from chief.provider.base import (
    Completion,
    Progress,
    ProviderError,
    TextDelta,
    ToolCall,
)
from chief.provider.openrouter import OpenRouterProvider

TEXT = "Café 🎉"


def _openrouter_wire() -> list[bytes]:
    def delta(**fields: Any) -> dict[str, Any]:
        return {"choices": [{"delta": fields}]}

    def call(index: int, arguments: str, **fields: Any) -> dict[str, Any]:
        function = {**fields.pop("function", {}), "arguments": arguments}
        return delta(tool_calls=[{"index": index, "function": function, **fields}])

    chunks = [
        delta(content=TEXT),
        call(1, '{"n"', id="b", function={"name": "second"}),
        call(0, '{"n": ', id="a", function={"name": "first"}),
        call(1, ": 2}"),
        call(0, "1}"),
    ]
    lines = [f"data: {json.dumps(c, ensure_ascii=False)}\n\n".encode() for c in chunks]
    return [*lines, b"data: [DONE]\n\n"]


def _anthropic_wire() -> list[bytes]:
    def start(index: int, **block: Any) -> dict[str, Any]:
        return {"type": "content_block_start", "index": index, "content_block": block}

    def delta(index: int, kind: str, **fields: Any) -> dict[str, Any]:
        body = {"type": kind, **fields}
        return {"type": "content_block_delta", "index": index, "delta": body}

    events = [
        start(0, type="text", text=""),
        delta(0, "text_delta", text=TEXT),
        start(2, type="tool_use", id="b", name="second"),
        start(1, type="tool_use", id="a", name="first"),
        delta(2, "input_json_delta", partial_json='{"n"'),
        delta(1, "input_json_delta", partial_json='{"n": '),
        delta(2, "input_json_delta", partial_json=": 2}"),
        delta(1, "input_json_delta", partial_json="1}"),
        {"type": "message_stop"},
    ]
    return [
        f"event: {e['type']}\ndata: {json.dumps(e, ensure_ascii=False)}\n\n".encode()
        for e in events
    ]


BACKENDS = pytest.mark.parametrize(
    ("backend", "wire"),
    [
        (OpenRouterProvider, _openrouter_wire()),
        (AnthropicProvider, _anthropic_wire()),
    ],
    ids=["openrouter", "anthropic"],
)


class _Body(httpx.AsyncByteStream):
    """Sends the pieces, then drops the connection if ``drop`` is set."""

    def __init__(self, pieces: list[bytes], drop: bool = False) -> None:
        self._pieces, self._drop = pieces, drop

    async def __aiter__(self) -> AsyncIterator[bytes]:
        for piece in self._pieces:
            yield piece
        if self._drop:
            raise httpx.ReadError("reset")


async def _collect(
    backend: Callable[..., Any], bodies: list[_Body | None]
) -> tuple[list[Any], ProviderError | None, int]:
    """Serve one body per request (None refuses it); return events, error, calls."""
    calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        body = bodies[calls - 1]
        if body is None:
            raise httpx.ConnectError("refused")
        return httpx.Response(200, stream=body)

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    provider = backend("k", client=client, max_retries=2, retry_backoff=0)
    events: list[Any] = []
    try:
        async for event in provider.stream(model="m", messages=[], tools=[]):
            events.append(event)
    except ProviderError as exc:
        return events, exc, calls
    return events, None, calls


@BACKENDS
@pytest.mark.parametrize("size", [1, 7, 100_000])
async def test_a_stream_reads_the_same_however_the_bytes_are_cut(
    backend: Callable[..., Any], wire: list[bytes], size: int
) -> None:
    # One byte at a time splits every character, line and event.
    raw = b": keep-alive\n\n" + b"".join(wire)
    pieces = [raw[i : i + size] for i in range(0, len(raw), size)]
    events, error, _ = await _collect(backend, [_Body(pieces)])
    assert error is None
    final = events.pop()
    # Each argument piece is progress: it moves the quiet check, not the page.
    assert events == [TextDelta(TEXT), *[Progress()] * 4]
    assert isinstance(final, Completion) and final.text == TEXT
    # Fragments of two calls arrive interleaved, the second call first.
    assert final.tool_calls == (
        ToolCall("a", "first", {"n": 1}),
        ToolCall("b", "second", {"n": 2}),
    )


@BACKENDS
async def test_only_a_drop_before_any_data_is_retried_and_only_twice(
    backend: Callable[..., Any], wire: list[bytes]
) -> None:
    good = _Body(wire)
    # A keep-alive comment is not data: the model has produced nothing yet.
    idle_drop = _Body([b": keep-alive\n\n"], drop=True)
    events, error, calls = await _collect(backend, [None, idle_drop, good])
    assert (error, calls) == (None, 3)
    assert events[0] == TextDelta(TEXT)

    events, error, calls = await _collect(backend, [None, None, None, good])
    assert (events, calls) == ([], 3)
    assert "ConnectError" in str(error) and "model m" in str(error)

    # Any data was generated and billed, so asking again would pay twice.
    events, error, calls = await _collect(backend, [_Body(wire[:1], drop=True), good])
    assert "ReadError" in str(error) and calls == 1
