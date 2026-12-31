"""OpenAI-shape transcript -> Anthropic Messages API request body.

The provider seam's contract is the OpenAI dict shape, so the Anthropic backend
translates at the edge: every ``system`` message (leading prompt, compaction
note) is lifted into the top-level ``system`` field in order; assistant
``tool_calls`` become ``tool_use`` blocks; consecutive ``tool`` messages fold
into one user turn of ``tool_result`` blocks (Anthropic requires every result
of a parallel round in a single user message).
"""

import logging
from typing import Any

from chief.provider.base import EMPTY_TURN, ToolSpec, parse_arguments

logger = logging.getLogger(__name__)

# USD per million (input, output) tokens. The Messages API reports tokens, not
# dollars, so without this the budget cap would be inert on this backend. An
# unlisted model (a dated snapshot, a future release) is a per-token key
# spending real money, so it is priced at the table's top rate, never 0.
PRICES: dict[str, tuple[float, float]] = {
    "claude-fable-5-2": (8.0, 40.0),
    "claude-opus-5-6": (4.0, 20.0),
    "claude-sonnet-5-6": (2.0, 10.0),
    "claude-fable-5-1": (10.0, 50.0),
    "claude-opus-5-5": (4.0, 20.0),
    "claude-sonnet-5-5": (2.0, 10.0),
    "claude-haiku-5-5": (0.10, 0.50),
    "claude-haiku-4-5": (1.0, 5.0),
}
#: What a whole call costs once its prompt is over so many tokens, where that differs.
LONG_PRICES: dict[str, tuple[int, tuple[float, float]]] = {
    "claude-haiku-5-5": (100_000, (0.50, 2.50)),
}


_warned: set[str] = set()


def cost_usd(model: str, input_tokens: int, output_tokens: int) -> float:
    """Return the dollar cost of one call; an unlisted model is charged the top rate.

    Args:
        model: Model id the call used.
        input_tokens: Prompt tokens billed.
        output_tokens: Completion tokens billed.

    Returns:
        The cost in US dollars.
    """
    price = PRICES.get(model)
    if price is None:
        price = max(PRICES.values())
        if model not in _warned:
            _warned.add(model)
            logger.warning(
                "anthropic: no price for %s; budgeting at the top rate %s/%s per MTok",
                model,
                *price,
            )
    if (long := LONG_PRICES.get(model)) and input_tokens > long[0]:
        price = long[1]
    price_in, price_out = price
    return (input_tokens * price_in + output_tokens * price_out) / 1_000_000


def to_anthropic_request(
    model: str,
    messages: list[dict[str, Any]],
    tools: list[ToolSpec],
    *,
    max_tokens: int,
    effort: str | None = None,
) -> dict[str, Any]:
    """Build a streaming ``/v1/messages`` body from a chief transcript.

    Never carries a temperature: newer Claude models refuse one.

    Args:
        model: Model id to request.
        messages: Transcript in the OpenAI dict shape.
        tools: Tools the model may call.
        max_tokens: Output token cap for the request.
        effort: Reasoning effort level, sent as ``output_config.effort``;
            None omits it.

    Returns:
        The request body.
    """
    system = [str(m.get("content") or "") for m in messages if m["role"] == "system"]
    body: dict[str, Any] = {
        "model": model,
        "max_tokens": max_tokens,
        "stream": True,
        "messages": _opening_user(
            _turns([m for m in messages if m["role"] != "system"])
        ),
    }
    if system:
        body["system"] = "\n\n".join(system)
    if effort is not None:
        body["output_config"] = {"effort": effort}
    if tools:
        body["tools"] = [
            {"name": t.name, "description": t.description, "input_schema": t.parameters}
            for t in tools
        ]
    return body


# The API wants a conversation to open with a user turn. A transcript can open on
# an assistant one (an approval outcome after /clear), so a line goes in front of it
# here, in the request only; the stored transcript keeps no such line.
_OPENING = "(earlier messages are not shown)"


def _opening_user(turns: list[dict[str, Any]]) -> list[dict[str, Any]]:
    if turns and turns[0]["role"] == "user":
        return turns
    return [{"role": "user", "content": [{"type": "text", "text": _OPENING}]}, *turns]


def _turns(messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
    turns: list[dict[str, Any]] = []
    for message in messages:
        if message["role"] == "tool":
            result = {
                "type": "tool_result",
                "tool_use_id": message["tool_call_id"],
                "content": str(message.get("content") or ""),
            }
            if turns and _is_result_turn(turns[-1]):
                turns[-1]["content"].append(result)
            else:
                turns.append({"role": "user", "content": [result]})
        elif message["role"] == "assistant" and (
            message.get("tool_calls") or (turns and turns[-1]["role"] == "assistant")
        ):
            _add_assistant(turns, message)
        elif message["role"] == "user" and turns and turns[-1]["role"] == "user":
            # A message injected mid-turn follows the tool results, and a
            # pre_turn hook block precedes the user's message; the API refuses
            # two consecutive user turns, so the later one joins the earlier.
            earlier = _as_blocks(turns[-1]["content"])
            added = _as_blocks(_blocks(message.get("content") or EMPTY_TURN))
            turns[-1]["content"] = [*earlier, *added]
        else:
            content = _blocks(message.get("content") or EMPTY_TURN)
            turns.append({"role": message["role"], "content": content})
    return turns


def _add_assistant(turns: list[dict[str, Any]], message: dict[str, Any]) -> None:
    blocks = _assistant_blocks(message)
    if not turns or turns[-1]["role"] != "assistant":
        turns.append({"role": "assistant", "content": blocks})
        return
    # A synthetic call or a notice follows the model's last reply; the API
    # refuses two assistant turns in a row, so it joins that one.
    turns[-1]["content"] = [*_as_blocks(turns[-1]["content"]), *blocks]


def _as_blocks(content: Any) -> list[dict[str, Any]]:
    """Wrap a plain-string turn as one text block; a block list passes through."""
    if isinstance(content, str):
        return [{"type": "text", "text": content}]
    return list(content)


def _blocks(content: Any) -> Any:
    """Turn OpenAI content parts into Anthropic blocks; a string passes through."""
    if not isinstance(content, list):
        return content
    blocks: list[dict[str, Any]] = []
    for part in content:
        if part.get("type") == "image_url":
            header, _, data = str(part["image_url"]["url"]).partition(",")
            media = header.removeprefix("data:").split(";", 1)[0]
            blocks.append(
                {
                    "type": "image",
                    "source": {"type": "base64", "media_type": media, "data": data},
                }
            )
        else:
            blocks.append({"type": "text", "text": str(part.get("text", ""))})
    return blocks


def _is_result_turn(turn: dict[str, Any]) -> bool:
    content = turn["content"]
    return (
        turn["role"] == "user"
        and isinstance(content, list)
        and bool(content)
        and content[0].get("type") == "tool_result"
    )


def _assistant_blocks(message: dict[str, Any]) -> list[dict[str, Any]]:
    blocks: list[dict[str, Any]] = []
    if text := message.get("content"):
        blocks.append({"type": "text", "text": str(text)})
    for call in message.get("tool_calls") or []:
        function = call["function"]
        blocks.append(
            {
                "type": "tool_use",
                "id": call["id"],
                "name": function["name"],
                "input": _parse_input(function.get("arguments")),
            }
        )
    return blocks


def _parse_input(arguments: Any) -> dict[str, Any]:
    if isinstance(arguments, dict):
        return arguments
    return parse_arguments(str(arguments or ""))
