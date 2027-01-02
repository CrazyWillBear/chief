"""The thread's model writes its own compaction note: request, cap, failures."""

import asyncio
import json
from pathlib import Path
from typing import Any

import pytest

from chief.agent.compaction import DEFAULT_RATIO, Compactor
from chief.agent.compaction_note import CompactionError
from chief.agent.session import Session
from chief.config import Config
from chief.persistence.store import MessageStore
from chief.provider.base import (
    NOTE_PREFIX,
    ProviderError,
    ToolSpec,
    is_context_overflow,
)
from chief.tools import Tool, ToolRegistry
from tests.agent.test_compaction import FixedWindow, chat
from tests.agent.test_compaction_keep import step
from tests.fakes import FakeProvider, text_turn

SYSTEM = "You are chief."
INSTRUCTION = "Write the note."
TOO_LONG = ProviderError("OpenRouter HTTP 400: maximum context length is 1000 tokens")


def compactor(
    provider: FakeProvider, tmp_path: Path, cap: int = 7500, window: int = 10_000_000
) -> Compactor:
    prompt = tmp_path / "compaction.md"
    prompt.write_text(INSTRUCTION)
    return Compactor(
        provider,
        "summarizer",
        FixedWindow(window),
        prompt_file=prompt,
        note_max_tokens=cap,
    )


def long_note(tokens: int) -> str:
    return "n" * tokens * 4


async def compact(
    provider: FakeProvider, tmp_path: Path, **kwargs: Any
) -> list[dict[str, Any]] | None:
    cap = kwargs.pop("cap", 7500)
    messages = kwargs.pop("messages", chat(20))
    shortened = await compactor(provider, tmp_path, cap).compact(
        messages, system=SYSTEM, force=True, **kwargs
    )
    return None if shortened is None else shortened.messages


async def test_the_request_is_the_whole_transcript_under_the_system_prompt(
    tmp_path: Path,
) -> None:
    provider = FakeProvider([text_turn("the note")])
    messages = chat(20)
    compacted = await compact(provider, tmp_path, messages=messages, model="opus")
    assert compacted is not None
    assert compacted[0] == {"role": "system", "content": NOTE_PREFIX + "the note"}
    assert provider.models == ["opus"] and provider.tool_specs == [[]]
    system, *transcript, instruction = provider.calls[0]
    assert system == {"role": "system", "content": SYSTEM}
    assert transcript == messages  # the kept tail is in the request too
    assert instruction["role"] == "user"
    assert instruction["content"].startswith(INSTRUCTION)


async def test_without_a_thread_model_the_compactors_own_model_writes_the_note(
    tmp_path: Path,
) -> None:
    provider = FakeProvider([text_turn("n")])
    await compact(provider, tmp_path)
    assert provider.models == ["summarizer"]


async def test_the_instruction_says_how_much_stays_and_what_to_focus_on(
    tmp_path: Path,
) -> None:
    provider = FakeProvider([text_turn("n"), text_turn("n")])
    await compact(provider, tmp_path, focus="the migration plan")
    await compact(provider, tmp_path)
    focused, plain = (call[-1]["content"] for call in provider.calls)
    assert "The last 10 messages stay word for word" in focused
    assert "under 7500 tokens" in focused
    assert focused.endswith("Focus: the migration plan")
    assert "Focus:" not in plain


async def test_the_instruction_mentions_the_pinned_request(tmp_path: Path) -> None:
    provider = FakeProvider([text_turn("n")])
    messages = [
        {"role": "user", "content": "go"},
        *[m for i in range(30) for m in step(i)],
    ]
    await compact(provider, tmp_path, messages=messages)
    assert "the request they follow from" in provider.calls[0][-1]["content"]


async def test_the_prompt_file_is_read_fresh_each_compaction(tmp_path: Path) -> None:
    provider = FakeProvider([text_turn("n"), text_turn("n")])
    c = compactor(provider, tmp_path)
    await c.compact(chat(20), system=SYSTEM, force=True)
    (tmp_path / "compaction.md").write_text("Write it as a haiku.")
    await c.compact(chat(20), system=SYSTEM, force=True)
    assert provider.calls[1][-1]["content"].startswith("Write it as a haiku.")


async def test_a_missing_or_blank_prompt_file_fails_before_any_model_call(
    tmp_path: Path,
) -> None:
    provider = FakeProvider([text_turn("n")])
    started: list[bool] = []

    async def on_start() -> None:
        started.append(True)

    c = Compactor(
        provider, "m", FixedWindow(10_000_000), prompt_file=tmp_path / "nope.md"
    )
    with pytest.raises(CompactionError, match="nope.md"):
        await c.compact(chat(20), system=SYSTEM, force=True, on_start=on_start)
    (tmp_path / "nope.md").write_text("  \n")
    with pytest.raises(CompactionError, match="empty"):
        await c.compact(chat(20), system=SYSTEM, force=True, on_start=on_start)
    assert provider.calls == [] and started == []


async def test_a_note_over_the_cap_is_sent_back_with_the_exact_reminders(
    tmp_path: Path,
) -> None:
    big = long_note(150)  # 150 tokens against a cap of 100
    provider = FakeProvider([text_turn(big)] * 3 + [text_turn("short enough")])
    compacted = await compact(provider, tmp_path, cap=100)
    assert compacted is not None
    assert compacted[0]["content"] == NOTE_PREFIX + "short enough"
    assert len(provider.calls) == 4
    first = provider.calls[0]
    for attempt, reminder in enumerate(
        [
            "Note is 150 tokens, please trim to 100.",
            "Note is 150 tokens, please trim to 100.",
            "Compaction will fail if one more failed attempt is made. "
            "Cut your note down significantly to avoid this.",
        ],
        start=1,
    ):
        # The same request goes on: each failed note, then its reminder.
        call = provider.calls[attempt]
        assert call[: len(first)] == first
        assert call[len(first) :][-2:] == [
            {"role": "assistant", "content": big},
            {"role": "user", "content": reminder},
        ]
        assert len(call) == len(first) + 2 * attempt


async def test_a_note_still_over_the_cap_after_four_attempts_fails(
    tmp_path: Path,
) -> None:
    provider = FakeProvider([text_turn(long_note(150))] * 5)
    with pytest.raises(CompactionError, match="150 tokens.*cap of 100"):
        await compact(provider, tmp_path, cap=100)
    assert len(provider.calls) == 4


async def test_an_empty_note_fails_without_another_try(tmp_path: Path) -> None:
    provider = FakeProvider([text_turn(""), text_turn("late")])
    with pytest.raises(CompactionError, match="empty"):
        await compact(provider, tmp_path)
    assert len(provider.calls) == 1


async def test_a_provider_error_fails_the_compaction_right_away(
    tmp_path: Path,
) -> None:
    provider = FakeProvider(
        [ProviderError("OpenRouter HTTP 500: boom"), text_turn("n")]
    )
    with pytest.raises(CompactionError, match="boom"):
        await compact(provider, tmp_path)
    assert len(provider.calls) == 1


async def test_a_too_long_request_is_retried_once_with_a_reduced_copy(
    tmp_path: Path,
) -> None:
    messages = [
        {"role": "system", "content": NOTE_PREFIX + "older note"},
        *chat(6),
        {"role": "user", "content": "run it"},
        *step(1, "R" * 40_000),
        {"role": "assistant", "content": "done"},
    ]
    provider = FakeProvider([TOO_LONG, text_turn("the note")])
    compacted = await compact(provider, tmp_path, messages=messages)
    assert compacted is not None and compacted[0]["content"].endswith("the note")
    full, reduced = provider.calls
    assert full[1:-1] == messages
    system, note, marker, *rest, instruction = reduced
    assert system["content"] == SYSTEM and note == messages[0]
    omitted = len(messages) - 1 - len(rest)  # all but the note and what is left
    assert marker == {
        "role": "system",
        "content": f"[{omitted} earlier messages omitted]",
    }
    assert rest[0] == messages[9] and rest[-1] == messages[-1]  # the newer half
    assert "[trimmed for compaction]" in json.dumps(reduced)  # the 10k-token result
    assert "[trimmed for compaction]" not in json.dumps(full)
    assert instruction == full[-1]


async def test_the_reduced_copy_never_opens_on_a_tool_result(tmp_path: Path) -> None:
    request = {"role": "user", "content": "go"}
    messages = [request, *[m for i in range(16) for m in step(i)]]
    provider = FakeProvider([TOO_LONG, text_turn("note")])
    assert await compact(provider, tmp_path, messages=messages) is not None
    marker, pinned, first = provider.calls[1][1:4]
    # Half would start on a result; past it is a call, so the request it
    # continues is pinned ahead of it and the copy still opens on a user turn.
    assert marker["content"] == "[16 earlier messages omitted]"
    assert pinned == request
    assert first == messages[17] and first["role"] == "assistant"


async def test_the_reduced_copy_opens_on_a_user_turn_in_plain_chat(
    tmp_path: Path,
) -> None:
    messages = [*chat(8), {"role": "assistant", "content": "and one more"}]
    provider = FakeProvider([TOO_LONG, text_turn("note")])
    assert await compact(provider, tmp_path, messages=messages) is not None
    body = provider.calls[1][2:-1]  # after the system prompt and the marker
    assert body[0]["role"] == "user"


async def test_the_note_request_carries_the_threads_tools(tmp_path: Path) -> None:
    spec = ToolSpec(name="shell", description="run", parameters={})
    provider = FakeProvider([text_turn("note")])
    assert await compact(provider, tmp_path, tools=[spec]) is not None
    assert provider.tool_specs == [[spec]]


async def test_a_request_still_too_long_when_reduced_fails(tmp_path: Path) -> None:
    provider = FakeProvider([TOO_LONG, TOO_LONG, text_turn("never reached")])
    with pytest.raises(CompactionError, match="context length"):
        await compact(provider, tmp_path)
    assert len(provider.calls) == 2


async def test_a_reduced_request_that_gets_a_long_note_still_climbs_the_ladder(
    tmp_path: Path,
) -> None:
    provider = FakeProvider([TOO_LONG, text_turn(long_note(150)), text_turn("ok")])
    compacted = await compact(provider, tmp_path, cap=100)
    assert compacted is not None and compacted[0]["content"].endswith("ok")
    assert len(provider.calls) == 3


@pytest.mark.parametrize(
    "text",
    [
        "OpenRouter HTTP 400: This endpoint's maximum context length is 200000 tokens",
        "OpenAI HTTP 400: context_length_exceeded",
        'Anthropic HTTP 400: {"message": "prompt is too long: 210000 > 200000"}',
        "OpenRouter HTTP 400: input token count exceeds the maximum number of tokens",
        "Input is too long for requested model",
        "Too many tokens in the request",
        "HTTP 400: This model's maximum prompt length is 131072 but it has 140000",
        "HTTP 400: the request exceeds the available context size, try increasing it",
    ],
)
def test_providers_context_overflow_refusals_are_recognized(text: str) -> None:
    assert is_context_overflow(ProviderError(text))


@pytest.mark.parametrize(
    "text",
    [
        "OpenRouter HTTP 429: rate limited",
        "OpenRouter HTTP 401: invalid api key",
        "model stream error: overloaded",
        "model stream error: too many tokens per minute",
        "Anthropic stream error rate_limit_error: too many tokens",
        "HTTP 400: max_tokens is above the maximum reply length of 8192",
        "HTTP 400: max_tokens is above this model's maximum completion length",
        "HTTP 429: maximum prompt length per minute reached",
        "model stream error: rate limit: exceeds the available context size",
    ],
)
def test_other_provider_errors_are_not_overflow(text: str) -> None:
    assert not is_context_overflow(ProviderError(text))


def session_for(
    store: MessageStore,
    provider: FakeProvider,
    history: list[dict[str, Any]],
    compactor: Compactor,
) -> Session:
    return Session(
        thread_key="t",
        provider=provider,
        tools=ToolRegistry(),
        store=store,
        model="thread-model",
        system_prompt="BASE PROMPT",
        history=list(history),
        turn_semaphore=asyncio.Semaphore(1),
        compactor=compactor,
    )


async def test_a_failed_threshold_compaction_still_runs_the_turn(
    store: MessageStore, tmp_path: Path
) -> None:
    history = chat(20)
    await store.ensure_session("t", "cli")
    await store.append("t", history)
    # The window is tiny, so the threshold trips; the note call is refused.
    provider = FakeProvider(
        [ProviderError("OpenRouter HTTP 500: boom"), text_turn("hi")]
    )
    session = session_for(
        store, provider, history, compactor(provider, tmp_path, window=100)
    )
    result = await session.run_turn("q", lambda _: asyncio.sleep(0), sender="owner")
    assert result.text == "hi"
    persisted = await store.load("t")
    assert persisted[: len(history)] == history  # no note, nothing folded
    assert [m["role"] for m in persisted[-2:]] == ["user", "assistant"]
    assert len(persisted) == len(history) + 2


async def test_a_failed_threshold_compaction_backs_off_for_a_few_turns(
    store: MessageStore, tmp_path: Path
) -> None:
    history = chat(20)
    await store.ensure_session("t", "cli")
    await store.append("t", history)
    boom = ProviderError("OpenRouter HTTP 500: boom")
    provider = FakeProvider([boom, text_turn("one"), text_turn("two")])
    session = session_for(
        store, provider, history, compactor(provider, tmp_path, window=100)
    )
    for text in ("q1", "q2"):
        await session.run_turn(text, lambda _: asyncio.sleep(0), sender="owner")
    # One failed note call, then two plain turns: no note call on the second.
    assert len(provider.calls) == 3


async def test_a_session_sends_its_tools_with_the_note_request(
    store: MessageStore, tmp_path: Path
) -> None:
    async def noop() -> str:
        return ""

    spec = ToolSpec(name="noop", description="", parameters={})
    registry = ToolRegistry()
    registry.register(Tool(spec, noop))
    history = chat(20)
    await store.ensure_session("t", "cli")
    await store.append("t", history)
    provider = FakeProvider([text_turn("note")])
    session = Session(
        thread_key="t",
        provider=provider,
        tools=registry,
        store=store,
        model="m",
        system_prompt="s",
        history=list(history),
        turn_semaphore=asyncio.Semaphore(1),
        compactor=compactor(provider, tmp_path),
    )
    assert (await session.compact()).status == "compacted"
    assert provider.tool_specs == [[spec]]


async def test_a_failed_forced_compaction_says_why_and_changes_nothing(
    store: MessageStore, tmp_path: Path
) -> None:
    history = chat(20)
    await store.ensure_session("t", "cli")
    await store.append("t", history)
    provider = FakeProvider([ProviderError("OpenRouter HTTP 500: boom")])
    session = session_for(store, provider, history, compactor(provider, tmp_path))
    reply = (await session.compact()).message
    assert reply.startswith("compaction failed:") and "boom" in reply
    assert await store.load("t") == history
    assert session._messages == history


async def test_a_forced_compaction_focuses_the_note(
    store: MessageStore, tmp_path: Path
) -> None:
    history = chat(20)
    await store.ensure_session("t", "cli")
    await store.append("t", history)
    provider = FakeProvider([text_turn("note")])
    session = session_for(store, provider, history, compactor(provider, tmp_path))
    assert (await session.compact("the deploy")).status == "compacted"
    assert provider.calls[0][-1]["content"].endswith("Focus: the deploy")
    assert provider.models == ["thread-model"]


async def test_the_note_request_reuses_the_last_turns_system_prompt(
    store: MessageStore, tmp_path: Path
) -> None:
    history = chat(20)
    await store.ensure_session("t", "cli")
    await store.append("t", history)
    provider = FakeProvider([text_turn("note"), text_turn("hi"), text_turn("note two")])
    session = session_for(store, provider, history, compactor(provider, tmp_path))
    await session.compact()
    assert provider.calls[0][0] == {"role": "system", "content": "BASE PROMPT"}
    await session.run_turn("q", lambda _: asyncio.sleep(0), sender="owner")
    turn_system = provider.calls[1][0]["content"]
    session._messages.extend(chat(20))
    await session.compact()
    assert provider.calls[2][0] == {"role": "system", "content": turn_system}


def test_the_shipped_prompt_file_names_every_section_of_the_note() -> None:
    text = Config().compaction_prompt_file.read_text()
    sections = (
        "Current request",
        "Status",
        "Promises",
        "Facts",
        "Didn't work",
        "Things set up",
        "Misc notes",
    )
    assert all(f"## {name}\n" in text for name in sections)


def test_the_compactor_and_the_config_default_to_the_same_ratio() -> None:
    assert DEFAULT_RATIO == Config().compaction_ratio == 0.40
