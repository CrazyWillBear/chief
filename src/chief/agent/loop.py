"""The tool loop: call the model, run its tool calls, repeat until text-only.

Mutates the caller's ``messages`` list in place (assistant turns and tool
results are appended) so the session owns the full transcript afterwards.
Tool results pass through the optional ``post_tool`` screen before they are
appended, so a hook can tag or withhold untrusted output before the model
reads it.
"""

import json
from collections.abc import Awaitable, Callable
from functools import partial
from typing import Any

from chief.agent.inbox import Injections, OnInterim
from chief.agent.model_call import (
    OnDelta,
    assistant_message,
    is_empty,
    stream_once,
)
from chief.agent.reply_reminder import Owed, Reply
from chief.agent.timestamps import tool_message
from chief.hooks.context import TurnResult
from chief.hooks.posttool import PostTool
from chief.hooks.pretool import CURRENT_TURN, Turn
from chief.provider.base import (
    Completion,
    Provider,
    ProviderError,
    ToolCall,
    Usage,
    is_context_overflow,
)
from chief.tools import SentText, ToolDispatcher

# Fires as each requested tool call fires, so an observer can emit a name-only
# tool tick to a watching client (#263). Independent of on_commit (which
# persists) — this one is purely for live streaming.
OnTool = Callable[[ToolCall], Awaitable[None]]

# Fires after a tool result lands (post-screen), so an observer can stream the
# result body live (inline mode). Distinct from on_tool, which fires before the
# call runs and so has no result yet.
OnToolResult = Callable[[ToolCall, str], Awaitable[None]]

# Fires right after a message (assistant turn or tool result) is appended to
# ``messages``, so a caller can persist it immediately instead of waiting for
# the whole turn to finish — the transcript view's "pending" tool-call state
# depends on this landing in the store as it happens (#261).
OnCommit = Callable[[dict[str, Any]], Awaitable[None]]

# Fires with each model call's usage as it lands, so a caller whose turn may be
# cancelled midway (a detached subagent) still records what it spent.
OnUsage = Callable[[Usage], Awaitable[None]]

# Shortens the transcript in place. Given where the turn starts, it returns
# where it starts now, or None when it shortened nothing.
Shorten = Callable[[list[dict[str, Any]], int], Awaitable[int | None]]

# Backstop against a model that never stops calling tools; generous because
# real multi-step work legitimately chains many calls. REPEAT_LIMIT catches
# identical repeats and the session's SpendStop a spent budget; this catches
# the rest.
MAX_ITERATIONS = 100

# Perseveration breaker: the same tool call with identical arguments ran this
# many times in one turn — a fourth run cannot yield new information, only
# burn spend (prod once repeated an identical mkdir/git-commit pair ~30 times
# in two minutes). The call is refused with a course-correcting error instead.
REPEAT_LIMIT = 3


async def run_turn(
    *,
    provider: Provider,
    model: str,
    messages: list[dict[str, Any]],
    tools: ToolDispatcher,
    on_delta: OnDelta,
    post_tool: PostTool | None = None,
    on_commit: OnCommit | None = None,
    on_tool: OnTool | None = None,
    on_tool_result: OnToolResult | None = None,
    injections: Injections | None = None,
    on_interim: OnInterim | None = None,
    on_reasoning: OnDelta | None = None,
    stop: Callable[[], Awaitable[bool]] | None = None,
    on_usage: OnUsage | None = None,
    max_iterations: int = MAX_ITERATIONS,
    effort: str | None = None,
    undelivered: bool = False,
    on_progress: Callable[[], None] | None = None,
    start: int | None = None,
    reply: Reply | None = None,
    shorten: Shorten | None = None,
    before_call: Shorten | None = None,
) -> TurnResult:
    """Drive the model until it answers with text and no tool calls.

    Owner messages injected mid-turn join the transcript after each tool batch.
    One still waiting when the model answers text-only means the owner spoke
    before that answer reached them: the answer goes out via ``on_interim`` and
    the turn continues on the new text, keeping the conversation in order.

    Reasoning is stored on its assistant message for display, but is stripped
    from everything sent to the model.

    Args:
        provider: Model provider to stream from.
        model: Model name for every call in the turn.
        messages: Transcript, extended in place.
        tools: Dispatcher that runs the model's tool calls.
        on_delta: Receives streamed answer text.
        post_tool: Screens each tool result before the model sees it.
        on_commit: Fires after each message is appended, to persist it.
        on_tool: Fires as each tool call starts.
        on_tool_result: Fires after each tool result lands.
        injections: Inbox of owner messages offered mid-turn.
        on_interim: Receives an answer superseded by a waiting injection.
        on_reasoning: Receives streamed reasoning text.
        stop: Checked before every model call; True ends the turn there with
            the last assistant text, so a stop already set costs no call (a
            subagent that called ``finish`` costs no further model call).
        on_usage: Sees each model call's usage as it lands.
        max_iterations: Cap on model calls in the turn.
        effort: Reasoning effort each call asks for; None leaves it to the
            model's default.
        undelivered: Text beside tool calls never reaches the user on this
            channel (iMessage, a subagent's parent), so each call shows the
            model that text tagged ``not-delivered``.
        on_progress: Told when the model writes output that is not text, such
            as a long tool call, so the quiet check does not call it stuck.
        start: Index in ``messages`` of the message that started this turn;
            the last one by default.
        reply: The tool that alone reaches the owner here, None where the turn's
            text does. With one, every message is stored as unsent. A turn about to
            end with an answer still owed (:class:`Owed`) gets a reminder. Neither
            the reminder nor a plain text answer to it is stored or streamed, nor
            is an empty first answer stored.
        shorten: Called when a request is refused as too long; the request is
            then sent once more. Without one the refusal is raised.
        before_call: Called before each model call, to shorten a transcript
            that has grown due; ``stop`` is checked again after it.

    Returns:
        The final text and summed usage, with what providers refused along
        the way; an error text on hitting the cap.

    Raises:
        ProviderError: The model answered with nothing at all, and again after
            a reminder where one was due.
    """
    usage = Usage()
    last_prompt = 0
    seen_calls: dict[tuple[str, str], int] = {}
    turn = Turn(messages, max(0, len(messages) - 1) if start is None else start)
    answer = last_text = ""
    notes: list[str] = []
    rejected: str | None = None

    answered = False
    owed = Owed(reply)
    owed.took(messages[turn.start :])
    reminder: list[dict[str, Any]] = []  # sent with the next call only

    def finish(
        text: str, *, from_host: bool = False, prompt_tokens: int = 0
    ) -> TurnResult:
        return TurnResult(
            text=text,
            usage=usage,
            last_prompt_tokens=prompt_tokens,
            from_host=from_host,
            notes=tuple(notes),
            rejected_effort=rejected,
        )

    for iteration in range(max_iterations):
        if stop is not None and await stop():
            return finish(last_text)
        if before_call is not None:
            moved = await before_call(messages, turn.start)
            if moved is not None:
                turn = Turn(messages, moved)
            # It may have taken long and spent the budget, even having failed.
            if stop is not None and await stop():
                return finish(last_text)
        call = partial(
            stream_once,
            provider,
            model,
            tools=tools,
            # Held back until it is clear whether the answer is kept.
            on_delta=_drop if reminder else on_delta,
            on_reasoning=None if reminder else on_reasoning,
            effort=effort,
            undelivered=undelivered,
            on_progress=on_progress,
        )
        try:
            completion = await call(messages=[*messages, *reminder])
        except ProviderError as error:
            if shorten is None or not is_context_overflow(error):
                raise
            start = await shorten(messages, turn.start)
            if start is None:
                raise
            turn = Turn(messages, start)
            # The shortening took time and may have spent the budget itself.
            if stop is not None and await stop():
                return finish(last_text)
            completion = await call(messages=[*messages, *reminder])
        notes.extend(completion.notes)
        if completion.rejected_effort is not None:
            # Refused once: the rest of the turn asks for the model's default.
            rejected, effort = completion.rejected_effort, None
        usage = usage + completion.usage
        if on_usage is not None:
            await on_usage(completion.usage)
        # A spent budget pays for no reminder, and the last iteration leaves no
        # call to send one with.
        can_remind = (
            bool(owed.due())
            and iteration < max_iterations - 1
            and not (stop is not None and await stop())
        )
        nothing = not answered and is_empty(completion)
        if nothing and not can_remind:
            # Answering a fresh message with nothing at all is a dead backend,
            # not a reply; raised after usage so a billed call is still counted.
            # Where a reminder can follow, silence may be meant: ask first.
            raise ProviderError("the model returned an empty reply")
        answered = answered or not nothing
        dropped = nothing or (bool(reminder) and not completion.tool_calls)
        if reminder and not dropped:
            await _stream_held(completion, on_delta, on_reasoning)
        reminder = []
        if not dropped:
            answer, last_text = completion.text, completion.text or last_text
            last_prompt = completion.usage.prompt_tokens
            message = assistant_message(completion, unsent=reply is not None)
            messages.append(message)
            if on_commit is not None:
                await on_commit(message)
        # Never take on the last iteration: the model could not see the text,
        # so leave it for the inbox's close to hand back for requeueing.
        inbox = injections if iteration < max_iterations - 1 else None
        if not completion.tool_calls:
            if inbox is None or not inbox.pending():
                if not can_remind:
                    return finish(answer, prompt_tokens=last_prompt)
                reminder = owed.remind()
                continue
            if on_interim is not None and completion.text and not dropped:
                await on_interim(completion.text)
        else:
            await _dispatch_calls(
                completion.tool_calls,
                tools,
                turn,
                seen_calls,
                owed,
                post_tool,
                on_commit,
                on_tool,
                on_tool_result,
            )
        if inbox is not None:
            joined = await inbox.take()
            owed.took(joined)
            for user_message in joined:
                messages.append(user_message)
                if on_commit is not None:
                    await on_commit(user_message)
            inbox.committed()
    return finish("error: turn exceeded the tool-call iteration limit", from_host=True)


async def _drop(text: str) -> None:
    """Stream nothing."""


async def _stream_held(
    completion: Completion, on_delta: OnDelta, on_reasoning: OnDelta | None
) -> None:
    """Stream a kept answer that was held back while it was generated."""
    if on_reasoning is not None and completion.reasoning:
        await on_reasoning(completion.reasoning)
    if completion.text:
        await on_delta(completion.text)


async def _dispatch_calls(
    calls: tuple[ToolCall, ...],
    tools: ToolDispatcher,
    turn: Turn,
    seen_calls: dict[tuple[str, str], int],
    owed: Owed,
    post_tool: PostTool | None,
    on_commit: OnCommit | None,
    on_tool: OnTool | None,
    on_tool_result: OnToolResult | None,
) -> None:
    """Run a tool batch, noting the answers it sent."""
    for call in calls:
        if on_tool is not None:
            await on_tool(call)
        key = (call.name, json.dumps(call.arguments, sort_keys=True))
        seen_calls[key] = seen_calls.get(key, 0) + 1
        sent_at = None
        if seen_calls[key] > REPEAT_LIMIT:
            result = (
                f"error: this exact {call.name} call already ran "
                f"{REPEAT_LIMIT} times this turn with identical arguments "
                # "a different approach" used to sit here, which on a
                # repeated *denial* authorised the exact workaround the
                # gate's denial texts forbid (gate_text.py).
                "— repeating it cannot change the result. Stop. If "
                "something refused this call, do not look for another way "
                "to get the same effect — tell the owner. Otherwise "
                "rethink the approach or ask the owner for help."
            )
        else:
            # The gate's pre_tool hooks read the transcript from here.
            token = CURRENT_TURN.set(turn)
            try:
                result = await tools.dispatch(call)
            finally:
                CURRENT_TURN.reset(token)
            owed.ran(call.name, result)
            if isinstance(result, SentText):
                sent_at = result.at  # read now: a screen returns a plain string
            if post_tool is not None:
                result = await post_tool(call, result)
        message = tool_message(call.id, result, sent_at)
        turn.messages.append(message)
        if on_commit is not None:
            await on_commit(message)
        if on_tool_result is not None:
            await on_tool_result(call, result)
