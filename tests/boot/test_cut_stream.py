"""A model reply cut off mid-stream: the owner is told, nothing partial is kept,
no tool runs, and the next message in the same chat works. The provider is the
real OpenRouter client over a mock transport, so the stream parser is in the loop."""

import json
from pathlib import Path
from typing import Any

import httpx

from chief.provider.openrouter import OpenRouterProvider
from tests.boot.test_app import boot, make_config, read_finals, send_frame, shutdown

CUT_REPLY = (
    "error: the model's reply was cut off before it finished; send your message again"
)


def sse(*payloads: dict[str, Any]) -> bytes:
    return b"".join(f"data: {json.dumps(p)}\n\n".encode() for p in payloads)


# Half a reply and half a tool call, then the connection closes: no finish_reason,
# no [DONE].
CUT = sse(
    {"choices": [{"delta": {"content": "half a"}}]},
    {
        "choices": [
            {
                "delta": {
                    "tool_calls": [
                        {
                            "index": 0,
                            "id": "c1",
                            "function": {"name": "probe", "arguments": '{"x"'},
                        }
                    ]
                }
            }
        ]
    },
)
WHOLE = sse(
    {"choices": [{"delta": {"content": "back again"}, "finish_reason": "stop"}]}
)


async def test_a_cut_reply_is_an_error_and_the_next_message_works(
    tmp_path: Path, sock_path: Path
) -> None:
    replies = [CUT, WHOLE + b"data: [DONE]\n\n"]
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(200, content=replies.pop(0))

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    provider = OpenRouterProvider("k", client=client, max_retries=2, retry_backoff=0)
    config = make_config(tmp_path, sock_path)
    app, streams = await boot(config, provider)
    try:
        send_frame(streams, "hi", thread="t1")
        assert (await read_finals(streams, 1))[0]["text"] == CUT_REPLY
        assert len(requests) == 1, "a cut reply is never asked for again"

        transcript = await app.store.load("cli:t1")
        assert all("half a" not in str(m) for m in transcript)
        assert all(m["role"] != "tool" for m in transcript), "no tool ran"

        send_frame(streams, "again", thread="t1")
        assert (await read_finals(streams, 1))[0]["text"] == "back again"
    finally:
        await shutdown(app, streams)
        await client.aclose()
