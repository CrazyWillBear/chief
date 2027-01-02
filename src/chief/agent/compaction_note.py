"""Write the compaction note: the thread's own model summarizes its transcript.

The request is the transcript as it stands, under the thread's last system
prompt, ended by one instruction; the model's final text is the note. A note
over the cap goes back to the model to trim, four attempts in all. A request
the model's context cannot hold is retried once from a reduced copy — never
pre-estimated, so a roomy window pays nothing. Whatever else goes wrong raises
:class:`CompactionError`, and the caller's history stays as it was.
"""

import logging
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from chief.agent.compaction_keep import CHARS_PER_TOKEN, Split, trim_messages
from chief.agent.model_call import OnUsage, counting_cut_off
from chief.provider.base import (
    Completion,
    Provider,
    ProviderError,
    ToolSpec,
    for_model,
    is_context_overflow,
    is_note,
)

logger = logging.getLogger(__name__)

# What a model that wrote an over-cap note hears back, in order; a fourth
# over-cap note fails the compaction.
_REMINDERS = (
    "Note is {used} tokens, please trim to {cap}.",
    "Note is {used} tokens, please trim to {cap}.",
    "Compaction will fail if one more failed attempt is made. "
    "Cut your note down significantly to avoid this.",
)


class CompactionError(RuntimeError):
    """A compaction could not produce a note; the history is untouched."""


def instruction(prompt_file: Path, split: Split, focus: str | None, cap: int) -> str:
    """Build the request's closing user message.

    Args:
        prompt_file: The owner-editable instruction, read fresh each time.
        split: What stays word for word, which the note must not repeat.
        focus: What this compaction should concentrate on, if anything.
        cap: Tokens the note must stay under.

    Returns:
        The prompt file's text, then how much stays, then the focus.

    Raises:
        CompactionError: If the prompt file is missing, unreadable or blank.
    """
    try:
        text = prompt_file.read_text(encoding="utf-8").strip()
    except (OSError, UnicodeDecodeError) as error:
        raise CompactionError(f"cannot read {prompt_file}: {error}") from error
    if not text:
        raise CompactionError(f"{prompt_file} is empty")
    kept = f"The last {len(split.tail)} messages stay word for word after your note"
    if len(split.pinned) == 1:
        kept += ", along with the request they follow from"
    elif split.pinned:
        kept += ", along with the requests before them"
    parts = [text, f"{kept}. Keep the note under {cap} tokens."]
    if focus:
        parts.append(f"Focus: {focus}")
    return "\n\n".join(parts)


async def write_note(
    provider: Provider,
    model: str,
    system: str,
    transcript: list[dict[str, Any]],
    prompt: str,
    *,
    cap: int,
    trim_tokens: int,
    tools: Sequence[ToolSpec] = (),
    on_usage: OnUsage | None = None,
) -> str:
    """Have ``model`` write the note that stands in for ``transcript``.

    Args:
        provider: Streams the model's answer.
        model: The thread's own model.
        system: The system prompt the thread last ran under.
        transcript: The whole stored transcript, kept tail included.
        prompt: The closing instruction, from :func:`instruction`.
        cap: Tokens the note may take (chars over four).
        trim_tokens: Tool-output budget when the request has to be reduced.
        tools: The thread's tool specs, so its tool calls are well-formed.
        on_usage: Sees each model call's usage as it lands, whether or not a
            note comes of it.

    Returns:
        The note, no longer than ``cap``.

    Raises:
        CompactionError: On an empty note, one still over the cap after the
            last reminder, or a model call that failed.
    """
    request = [
        {"role": "system", "content": system},
        *for_model(transcript),
        {"role": "user", "content": prompt},
    ]
    try:
        return await _ladder(provider, model, request, cap, tools, on_usage)
    except ProviderError as error:
        if not is_context_overflow(error):
            raise CompactionError(f"model call failed: {error}") from error
    reduced = _reduced(request, trim_tokens)
    logger.warning(
        "compaction request too long for %s; retrying with %d of %d messages",
        model,
        len(reduced),
        len(request),
    )
    try:
        return await _ladder(provider, model, reduced, cap, tools, on_usage)
    except ProviderError as error:
        raise CompactionError(f"model call failed: {error}") from error


async def _ladder(
    provider: Provider,
    model: str,
    request: list[dict[str, Any]],
    cap: int,
    tools: Sequence[ToolSpec],
    on_usage: OnUsage | None,
) -> str:
    """Ask for the note, sending it back to trim for as long as it is over the cap."""
    messages = list(request)
    for reminder in (*_REMINDERS, None):
        note = await _complete(provider, model, messages, tools, on_usage)
        used = len(note) // CHARS_PER_TOKEN
        if not note:
            raise CompactionError("the model wrote an empty note")
        if used <= cap:
            return note
        if reminder is None:
            break
        messages += [
            {"role": "assistant", "content": note},
            {"role": "user", "content": reminder.format(used=used, cap=cap)},
        ]
    raise CompactionError(
        f"note is still {used} tokens after {len(_REMINDERS) + 1} attempts "
        f"(cap of {cap})"
    )


async def _complete(
    provider: Provider,
    model: str,
    messages: list[dict[str, Any]],
    tools: Sequence[ToolSpec],
    on_usage: OnUsage | None,
) -> str:
    done: Completion | None = None
    stream = provider.stream(model=model, messages=messages, tools=list(tools))
    async with counting_cut_off(on_usage) as see:
        async for event in stream:
            see(event)
            if isinstance(event, Completion):
                done = event
    if done is None:
        return ""
    if on_usage is not None:
        await on_usage(done.usage)
    return done.text.strip()


def _reduced(request: list[dict[str, Any]], trim_tokens: int) -> list[dict[str, Any]]:
    """Trim the tool output and drop the older half of the transcript."""
    system, *body, prompt = trim_messages(request, trim_tokens)
    note = [body.pop(0)] if body and is_note(body[0]) else []
    cut = len(body) // 2
    while cut < len(body) and body[cut]["role"] == "tool":
        cut += 1  # its call is among the dropped, and a lone result is refused
    kept = body[cut:]
    if kept and kept[0]["role"] != "user":
        # A model turn must follow a user turn: keep the request it continues.
        pin = next((m for m in reversed(body[:cut]) if m["role"] == "user"), None)
        kept = [pin, *kept] if pin is not None else kept
    dropped = len(body) - len(kept)
    marker = (
        [{"role": "system", "content": f"[{dropped} earlier messages omitted]"}]
        if dropped
        else []
    )
    return [system, *note, *marker, *kept, prompt]
