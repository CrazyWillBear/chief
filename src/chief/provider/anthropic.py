"""Native Anthropic Messages API implementation of the provider seam (SSE).

A peer of :mod:`chief.provider.openrouter`, selected per backend with
``provider_backends.<name>.kind: anthropic``. Thinking blocks are consumed and
dropped: the transcript is OpenAI-shaped, and a harness that strips thinking
gives the API's preserved-thinking check nothing to reject.
"""

from collections.abc import AsyncIterator
from typing import Any

import httpx

from chief.provider.anthropic_wire import cost_usd, to_anthropic_request
from chief.provider.base import (
    CUT_OFF,
    DEFAULT_SAMPLING,
    Completion,
    Progress,
    ProviderError,
    ProviderEvent,
    Sampling,
    StreamCut,
    TextDelta,
    ToolCall,
    ToolSpec,
    Usage,
    parse_arguments,
    parse_chunk,
)
from chief.provider.retry import stream_with_retry

_DEFAULT_BASE_URL = "https://api.anthropic.com/v1"
_API_VERSION = "2023-06-01"


class AnthropicProvider:
    """Streams turns from the Anthropic Messages API with an API key."""

    def __init__(
        self,
        api_key: str,
        *,
        base_url: str = _DEFAULT_BASE_URL,
        max_tokens: int = 16000,
        client: httpx.AsyncClient | None = None,
        max_retries: int = 2,
        retry_backoff: float = 0.5,
    ) -> None:
        """Create a provider that calls the Anthropic Messages API.

        Args:
            api_key: Anthropic API key.
            base_url: API root; a trailing slash is ignored.
            max_tokens: Output token cap sent with every request.
            client: HTTP client to use; one is created when omitted.
            max_retries: Retries for transport failures before any data arrives.
            retry_backoff: Seconds to wait between retries.
        """
        self._client = client or httpx.AsyncClient(
            timeout=httpx.Timeout(300, connect=30)
        )
        self._base_url = base_url.rstrip("/")
        self._headers = {"x-api-key": api_key, "anthropic-version": _API_VERSION}
        self._max_tokens = max_tokens
        self._max_retries = max_retries
        self._retry_backoff = retry_backoff

    async def stream(
        self,
        *,
        model: str,
        messages: list[dict[str, Any]],
        tools: list[ToolSpec],
        sampling: Sampling = DEFAULT_SAMPLING,
    ) -> AsyncIterator[ProviderEvent]:
        """Yield TextDeltas as tokens arrive; end with one priced Completion.

        Args:
            model: Model id to request.
            messages: Transcript in the OpenAI dict shape.
            tools: Tools the model may call.
            sampling: The effort to send; the temperature never is.
        """
        body = to_anthropic_request(
            model,
            messages,
            tools,
            max_tokens=self._max_tokens,
            effort=sampling.effort,
        )
        async for event in stream_with_retry(
            lambda progressed: self._attempt(body, progressed),
            max_retries=self._max_retries,
            backoff=self._retry_backoff,
            where=f"{self._base_url}, model {model}",
        ):
            yield event

    async def _attempt(
        self, body: dict[str, Any], progressed: list[bool]
    ) -> AsyncIterator[ProviderEvent]:
        acc = _Accumulator(str(body["model"]))
        async with self._client.stream(
            "POST", f"{self._base_url}/messages", json=body, headers=self._headers
        ) as response:
            if response.status_code != 200:
                text = (await response.aread()).decode(errors="replace")
                raise ProviderError(f"Anthropic HTTP {response.status_code}: {text}")
            async for line in response.aiter_lines():
                if not line.startswith("data: "):
                    continue
                progressed[0] = True
                event = parse_chunk(line[len("data: ") :], finished=acc.finished)
                if event is None:
                    break
                delta_text = acc.feed(event)
                if event.get("type") in ("message_start", "message_delta"):
                    yield Progress(acc.usage())
                if delta_text:
                    yield TextDelta(delta_text)
                elif _writes_tool_input(event):
                    yield Progress()
        if not acc.finished:
            raise StreamCut(CUT_OFF)
        yield acc.completion()


def _writes_tool_input(event: dict[str, Any]) -> bool:
    delta = event.get("delta") or {}
    return event.get("type") == "content_block_delta" and (
        delta.get("type") == "input_json_delta"
    )


class _Accumulator:
    """Assembles Messages API stream events into text, tool calls, and usage."""

    def __init__(self, model: str) -> None:
        self._model = model
        self._text: list[str] = []
        self._calls: dict[int, dict[str, str]] = {}
        self._input_tokens = 0
        self._output_tokens = 0
        # Set by message_stop or a non-null stop_reason; without one the reply is cut.
        self.finished = False

    def feed(self, event: dict[str, Any]) -> str:
        """Consume one stream event; return any new assistant text."""
        kind = event.get("type")
        if kind == "error":
            error = event.get("error") or {}
            raise ProviderError(
                f"Anthropic stream error {error.get('type')}: {error.get('message')}"
            )
        if kind == "message_start":
            usage = (event.get("message") or {}).get("usage") or {}
            self._input_tokens = int(usage.get("input_tokens", 0))
            self._output_tokens = int(usage.get("output_tokens", 0))
        elif kind == "message_delta":
            usage = event.get("usage") or {}
            self._output_tokens = int(usage.get("output_tokens", 0))
            if (event.get("delta") or {}).get("stop_reason"):
                self.finished = True
        elif kind == "message_stop":
            self.finished = True
        elif kind == "content_block_start":
            block = event.get("content_block") or {}
            if block.get("type") == "tool_use":
                self._calls[int(event["index"])] = {
                    "id": str(block["id"]),
                    "name": str(block["name"]),
                    "json": "",
                }
        elif kind == "content_block_delta":
            return self._delta(int(event["index"]), event.get("delta") or {})
        return ""

    def _delta(self, index: int, delta: dict[str, Any]) -> str:
        if delta.get("type") == "text_delta":
            text = str(delta.get("text", ""))
            self._text.append(text)
            return text
        if delta.get("type") == "input_json_delta" and index in self._calls:
            self._calls[index]["json"] += str(delta.get("partial_json", ""))
        return ""

    def usage(self) -> Usage:
        """Return the tokens and cost reported so far."""
        return Usage(
            prompt_tokens=self._input_tokens,
            completion_tokens=self._output_tokens,
            cost=cost_usd(self._model, self._input_tokens, self._output_tokens),
        )

    def completion(self) -> Completion:
        calls = tuple(
            ToolCall(
                id=slot["id"],
                name=slot["name"],
                arguments=parse_arguments(slot["json"]),
            )
            for _, slot in sorted(self._calls.items())
        )
        return Completion(
            text="".join(self._text), tool_calls=calls, usage=self.usage()
        )
