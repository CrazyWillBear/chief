"""One model call inside the tool loop.

Stream it, then shape its transcript message. Split out of ``loop.py`` (length
cap); the loop owns iteration, tool dispatch, and injections. Answer text is
cleaned of copied ``<chief:...>`` tags here, so no caller has to.
"""

import json
import logging
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from dataclasses import replace
from functools import partial
from typing import Any

from chief.provider.base import (
    EMPTY_TURN,
    Completion,
    Progress,
    Provider,
    ProviderError,
    ProviderEvent,
    ReasoningDelta,
    Sampling,
    StreamCut,
    TextDelta,
    ToolCall,
    Usage,
    for_model,
)
from chief.provider.images import UNSENT_KEY, loadable
from chief.provider.markers import TagFilter, strip_tags
from chief.tools import ToolDispatcher

logger = logging.getLogger(__name__)

OnDelta = Callable[[str], Awaitable[None]]

# Fires with each model call's usage as it lands, so a caller whose turn may be
# cancelled midway (a detached subagent) still records what it spent.
OnUsage = Callable[[Usage], Awaitable[None]]


@asynccontextmanager
async def counting_cut_off(
    on_usage: OnUsage | None,
) -> AsyncIterator[Callable[[ProviderEvent], None]]:
    """Count what a model call had used when it is cut off or fails.

    Args:
        on_usage: Given the usage known so far if the block raises.

    Yields:
        To be called with each event of the call's stream.
    """
    so_far: Usage | None = None

    def see(event: ProviderEvent) -> None:
        nonlocal so_far
        if isinstance(event, Progress | Completion) and event.usage is not None:
            so_far = event.usage

    try:
        yield see
    except BaseException:  # a cancel is how a stop cuts a call off
        if so_far is not None and on_usage is not None:
            await on_usage(so_far)
        raise


async def stream_once(
    provider: Provider,
    model: str,
    messages: list[dict[str, Any]],
    tools: ToolDispatcher,
    on_delta: OnDelta,
    on_reasoning: OnDelta | None,
    effort: str | None = None,
    undelivered: bool = False,
    on_progress: Callable[[], None] | None = None,
    on_cut_off: OnUsage | None = None,
) -> Completion:
    """Stream one model call, sending ``messages`` minus display-only keys.

    Stored reasoning is stripped and photos are loaded. A backend that refuses
    before streaming anything (a text-only model, an oversized request) gets one
    retry with the photos as ``[photo]`` stubs, so one picture can never brick a
    thread.

    Args:
        provider: Model provider to stream from.
        model: Model name.
        messages: Transcript to send.
        tools: Dispatcher whose specs are offered to the model.
        on_delta: Receives streamed answer text, copied tags removed.
        on_reasoning: Receives streamed reasoning text, if wanted.
        effort: Reasoning effort to ask for; None leaves it to the model's
            default (``chief.provider.sampling``).
        undelivered: Text beside tool calls never reaches the user on this
            channel, so the model is shown it tagged ``not-delivered``.
        on_progress: Told when output arrives that is not text, such as a tool
            call being written; it shows nothing, only proves the model is alive.
        on_cut_off: Given what the call had used when it ends without a
            completion, where the provider said by then. A completion's usage is
            the caller's to count.

    Returns:
        The final completion, copied tags removed from its text.

    Raises:
        ProviderError: The backend refused and a retry would not help.
        RuntimeError: The stream ended without a completion.
    """
    started: list[bool] = []
    attempt = partial(
        _stream,
        provider,
        model,
        messages,
        tools,
        on_delta,
        on_reasoning,
        started,
        Sampling(effort=effort),
        undelivered,
        on_progress,
        on_cut_off,
    )
    try:
        return await attempt(images=True)
    except ProviderError as exc:
        if started or isinstance(exc, StreamCut) or not loadable(messages):
            raise
        logger.warning("model %s refused the photos; retrying without them", model)
        return await attempt(images=False)


async def _stream(
    provider: Provider,
    model: str,
    messages: list[dict[str, Any]],
    tools: ToolDispatcher,
    on_delta: OnDelta,
    on_reasoning: OnDelta | None,
    started: list[bool],
    sampling: Sampling,
    undelivered: bool,
    on_progress: Callable[[], None] | None,
    on_cut_off: OnUsage | None,
    images: bool,
) -> Completion:
    completion: Completion | None = None
    stream = provider.stream(
        model=model,
        messages=for_model(
            messages, images=images, marked=True, undelivered=undelivered
        ),
        tools=tools.specs(),
        sampling=sampling,
    )
    tags = TagFilter()
    async with counting_cut_off(on_cut_off) as see:
        async for event in stream:
            see(event)
            # Usage alone is no output, so a refusal after it can still be retried.
            if not (isinstance(event, Progress) and event.usage):
                started.append(True)
            if isinstance(event, TextDelta):
                if text := tags.feed(event.text):
                    await on_delta(text)
            elif isinstance(event, ReasoningDelta):
                if on_reasoning is not None:
                    await on_reasoning(event.text)
            elif isinstance(event, Progress):
                if on_progress is not None:
                    on_progress()
            else:
                completion = event
        if tail := tags.flush():
            await on_delta(tail)
    if completion is None:
        raise RuntimeError("provider stream ended without a Completion")
    return replace(completion, text=strip_tags(completion.text))


def is_empty(completion: Completion) -> bool:
    """Say whether a completion has neither text nor tool calls.

    Args:
        completion: A finished model call.

    Returns:
        True when it is empty.
    """
    return not completion.text.strip() and not completion.tool_calls


def assistant_message(
    completion: Completion, *, unsent: bool = False
) -> dict[str, Any]:
    """Build the transcript message for a completion.

    Args:
        completion: The finished model call.
        unsent: The host sends its text nowhere, so mark the text as such.

    Returns:
        An assistant message; non-blank reasoning rides along under
        ``reasoning`` for display.
    """
    content = completion.text if completion.text.strip() else None
    if content is None and not completion.tool_calls:
        # An empty completion (no text, no calls) persisted as content=None
        # poisons the thread: Anthropic rejects every later turn with
        # "Assistant message must have either content, tool_calls".
        content = EMPTY_TURN
    message: dict[str, Any] = {"role": "assistant", "content": content}
    if unsent and content is not None:
        message[UNSENT_KEY] = True
    if completion.reasoning.strip():
        message["reasoning"] = completion.reasoning
    if completion.tool_calls:
        message["tool_calls"] = [_wire_call(call) for call in completion.tool_calls]
    return message


def _wire_call(call: ToolCall) -> dict[str, Any]:
    return {
        "id": call.id,
        "type": "function",
        "function": {"name": call.name, "arguments": json.dumps(call.arguments)},
    }
