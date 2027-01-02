"""What fills a chat's context, part by part, in estimated tokens.

Each part is sized as :func:`~chief.agent.compaction.estimate_tokens` sizes a
transcript, where a photo the model is no longer sent counts only as its stub.
The page scales the parts to the total it shows.
"""

import json
from collections.abc import Mapping, Sequence
from typing import Any

from chief.agent.compaction import tokens_each
from chief.provider.base import ToolSpec, is_note
from chief.provider.images import HOOK_KEY

_ROLE_PARTS = {"user": "people", "assistant": "replies", "tool": "results"}


def tools_text(specs: Sequence[ToolSpec]) -> str:
    """Write the tool specs out as their size is estimated.

    Args:
        specs: The tools a call offers.
    """
    return json.dumps(
        [{"n": t.name, "d": t.description, "p": t.parameters} for t in specs]
    )


def static_overhead(system: str, tools: Sequence[ToolSpec]) -> int:
    """Estimate the tokens every call carries beyond the transcript.

    Args:
        system: The system prompt.
        tools: The tool specs offered.

    Returns:
        The rough token count.
    """
    return (len(system) + len(tools_text(tools))) // 4


def _part_of(message: dict[str, Any]) -> str:
    if is_note(message):
        return "summary"
    if HOOK_KEY in message:
        return "notes"
    return _ROLE_PARTS.get(message["role"], "prompt")


def context_parts(
    messages: list[dict[str, Any]],
    *,
    prompt: str = "",
    sections: Mapping[str, str] | None = None,
    tools: Sequence[ToolSpec] = (),
) -> dict[str, int]:
    """Estimate each part of what a call sends.

    Args:
        messages: The transcript, with the blocks sent beside it.
        prompt: The system message's text before its sections.
        sections: The system message's sections by tag; ``skills`` is a package
            note and every other one an owner's file.
        tools: The tools the call offers.

    Returns:
        The tokens of each part that has any.
    """
    texts = {"prompt": prompt, "tools": tools_text(tools) if tools else ""}
    parts = {part: len(text) // 4 for part, text in texts.items()}
    for tag, text in (sections or {}).items():
        part = "notes" if tag == "skills" else "files"
        parts[part] = parts.get(part, 0) + len(text) // 4
    for message, tokens in zip(messages, tokens_each(messages), strict=True):
        part = _part_of(message)
        parts[part] = parts.get(part, 0) + tokens
    return {part: tokens for part, tokens in parts.items() if tokens}
