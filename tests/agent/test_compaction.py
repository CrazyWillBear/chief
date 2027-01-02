"""Compaction: folding old history into a note, live and persisted."""

import asyncio
from typing import Any

import pytest

from chief.agent.compaction import Compactor, estimate_tokens
from chief.agent.compaction_note import CompactionError
from chief.agent.session import Session
from chief.hooks import HookRegistry, TurnContext
from chief.persistence.store import MessageStore
from chief.provider.base import NOTE_PREFIX, STAMP_KEY, Completion, Usage
from chief.tools import ToolRegistry
from tests.fakes import FakeProvider, text_turn


class FixedWindow:
    """A WindowSource that reports one window for every model (test double)."""

    def __init__(self, window: int) -> None:
        self.window = window

    async def known(self, model: str) -> bool:
        return True

    async def resolve(self, model: str) -> int:
        return self.window


def compactor_for(
    provider: FakeProvider,
    messages: list[dict[str, Any]],
    *,
    keep_recent: int,
) -> Compactor:
    """A Compactor whose threshold lands just under ``messages`` (ratio=1.0, so
    the window is the threshold) — the old ``threshold=`` construction, now
    expressed through the per-model window seam."""
    return Compactor(
        provider,
        "m",
        FixedWindow(estimate_tokens(messages) - 1),
        ratio=1.0,
        keep_recent=keep_recent,
    )


def test_stored_reasoning_does_not_count_toward_the_compaction_threshold() -> None:
    plain = [{"role": "assistant", "content": "ok"}]
    shown = [{"role": "assistant", "content": "ok", "reasoning": "z" * 4000}]
    assert estimate_tokens(shown) == estimate_tokens(plain)


async def test_stored_reasoning_is_not_fed_to_the_summary() -> None:
    provider = FakeProvider([text_turn("summary")])
    messages = [
        {"role": m["role"], "content": m["content"], "reasoning": "SECRET-THOUGHT"}
        for m in chat(6)
    ]
    await compactor_for(provider, messages, keep_recent=2).compact(
        messages, system="s", force=True
    )
    assert provider.calls and "SECRET-THOUGHT" not in str(provider.calls[0])


def chat(n: int) -> list[dict[str, Any]]:
    turns: list[dict[str, Any]] = []
    for i in range(n):
        turns.append({"role": "user", "content": f"question {i} " + "x" * 200})
        turns.append({"role": "assistant", "content": f"answer {i} " + "y" * 200})
    return turns


STAMP = "[2026-11-12 17:30:05 EST, UTC-05:00]"


def test_a_stamp_counts_toward_the_compaction_threshold() -> None:
    # The threshold measures what a model is sent, and a model is sent the stamp.
    stored = [{"role": "user", "content": "hi", STAMP_KEY: STAMP}]
    sent = [{"role": "user", "content": f"{STAMP} hi"}]
    assert estimate_tokens(stored) == estimate_tokens(sent)


async def test_the_summary_sees_stamps_and_the_kept_tail_keeps_them() -> None:
    provider = FakeProvider([text_turn("summary")])
    messages = [{**m, STAMP_KEY: STAMP} if m["role"] == "user" else m for m in chat(6)]
    shortened = await compactor_for(provider, messages, keep_recent=2).compact(
        messages, system="s", force=True
    )
    assert shortened is not None
    # When things happened is exactly what a summary of the past must keep ...
    assert STAMP in provider.calls[0][1]["content"]
    # ... and what stays verbatim keeps its stamp key, so its prefix never moves.
    assert shortened.messages[1:] == messages[-2:]
    assert shortened.messages[1][STAMP_KEY] == STAMP


async def test_under_threshold_is_untouched() -> None:
    provider = FakeProvider([])
    compactor = Compactor(provider, "m", FixedWindow(10_000), ratio=1.0, keep_recent=4)
    assert await compactor.compact(chat(3), system="s") is None
    assert provider.calls == []


async def test_bigger_window_avoids_compaction() -> None:
    # Same transcript, but a large window keeps it under threshold: no compact.
    provider = FakeProvider([text_turn("s")])
    messages = chat(20)
    compactor = Compactor(
        provider, "m", FixedWindow(10_000_000), ratio=0.95, keep_recent=4
    )
    assert await compactor.compact(messages, system="s") is None
    assert provider.calls == []


async def test_ratio_lowers_the_threshold() -> None:
    # A big window but a tiny ratio pulls the threshold below the transcript.
    provider = FakeProvider([text_turn("s")])
    messages = chat(20)
    window = estimate_tokens(messages) * 10
    compactor = Compactor(provider, "m", FixedWindow(window), ratio=0.01, keep_recent=4)
    assert await compactor.compact(messages, system="s") is not None


async def test_force_compacts_below_threshold() -> None:
    provider = FakeProvider([text_turn("forced summary")])
    messages = chat(20)
    # Window is enormous, so the threshold would never trip on its own.
    compactor = Compactor(
        provider, "m", FixedWindow(10_000_000), ratio=0.95, keep_recent=4
    )
    shortened = await compactor.compact(messages, system="s", force=True)
    assert shortened is not None
    assert shortened.messages[0]["content"] == NOTE_PREFIX + "forced summary"


async def test_empty_summary_aborts_instead_of_destroying_history() -> None:
    # A model refusal / content-filter yields an empty summary. Truncating to an
    # empty note would permanently discard the history for nothing — abort.
    provider = FakeProvider([text_turn("")])
    messages = chat(20)
    compactor = Compactor(
        provider, "m", FixedWindow(10_000_000), ratio=0.95, keep_recent=4
    )
    with pytest.raises(CompactionError, match="empty"):
        await compactor.compact(messages, system="s", force=True)


async def test_compacts_old_history_into_a_leading_note() -> None:
    provider = FakeProvider([text_turn("the dense summary")])
    messages = chat(20)
    compactor = compactor_for(provider, messages, keep_recent=4)
    shortened = await compactor.compact(messages, system="s")
    assert shortened is not None
    compacted = shortened.messages
    assert compacted[0]["role"] == "system"
    assert compacted[0]["content"] == NOTE_PREFIX + "the dense summary"
    tail = compacted[1:]
    assert tail[0]["role"] == "user"  # split lands on a turn boundary
    assert tail == messages[-4:]
    # The note is written from the whole transcript, kept tail included.
    assert provider.calls[0][1:-1] == messages


async def test_split_never_severs_a_tool_exchange() -> None:
    messages = chat(6)
    messages.extend(
        [
            {"role": "user", "content": "do a thing " + "z" * 200},
            {"role": "assistant", "content": None, "tool_calls": [{"id": "c"}]},
            {"role": "tool", "tool_call_id": "c", "content": "result " + "z" * 200},
            {"role": "assistant", "content": "done " + "z" * 200},
        ]
    )
    provider = FakeProvider([text_turn("s")])
    compactor = compactor_for(provider, messages, keep_recent=3)
    shortened = await compactor.compact(messages, system="s")
    assert shortened is not None
    compacted = shortened.messages
    # keep_recent=3 would cut inside the tool exchange; the whole exchange
    # gets summarized instead, and nothing dangles.
    assert all(m.get("role") != "tool" for m in compacted[:1])
    assert compacted[1:] == [] or compacted[1]["role"] == "user"


async def test_session_compacts_live_and_persisted_history(
    store: MessageStore,
) -> None:
    history = chat(20)
    await store.ensure_session("t", "cli")
    await store.append("t", history)
    provider = FakeProvider([text_turn("summary note"), text_turn("the reply")])
    session = Session(
        thread_key="t",
        provider=provider,
        tools=ToolRegistry(),
        store=store,
        model="m",
        system_prompt="s",
        history=list(history),
        turn_semaphore=asyncio.Semaphore(1),
        compactor=compactor_for(provider, history, keep_recent=4),
    )
    result = await session.run_turn(
        "new question", lambda _: asyncio.sleep(0), sender="owner"
    )
    assert result.text == "the reply"
    persisted = await store.load("t")
    assert persisted[0]["content"].startswith(NOTE_PREFIX + "summary note")
    assert [m["role"] for m in persisted[-2:]] == ["user", "assistant"]
    assert persisted[-2]["content"] == "new question"
    assert len(persisted) == 1 + 4 + 2  # note + kept tail + the new turn


async def test_session_force_compact_below_threshold(store: MessageStore) -> None:
    history = chat(20)
    await store.ensure_session("t", "cli")
    await store.append("t", history)
    provider = FakeProvider([text_turn("forced note")])
    session = Session(
        thread_key="t",
        provider=provider,
        tools=ToolRegistry(),
        store=store,
        model="m",
        system_prompt="s",
        history=list(history),
        turn_semaphore=asyncio.Semaphore(1),
        # Huge window: the threshold never trips, so only force() compacts.
        compactor=Compactor(
            provider, "m", FixedWindow(10_000_000), ratio=0.95, keep_recent=4
        ),
    )
    reply = (await session.compact()).message
    assert reply.startswith("compacted")
    persisted = await store.load("t")
    assert persisted[0]["content"].startswith(NOTE_PREFIX + "forced note")
    assert len(persisted) == 1 + 4  # note + kept tail, no new turn


async def test_a_saved_hook_message_is_compacted_like_any_turn(
    store: MessageStore,
) -> None:
    hooks = HookRegistry()

    async def welcome(_turn: TurnContext) -> str:
        return "WELCOME"

    hooks.register_session_start("pkg", welcome)
    await store.ensure_session("t", "cli")
    replies = [text_turn(f"reply {i}") for i in range(3)]
    provider = FakeProvider([*replies, text_turn("folded note")])
    session = Session(
        thread_key="t",
        provider=provider,
        tools=ToolRegistry(),
        store=store,
        model="m",
        system_prompt="s",
        history=[],
        turn_semaphore=asyncio.Semaphore(1),
        hooks=hooks,
        owner_only=True,
        compactor=Compactor(
            provider, "m", FixedWindow(10_000_000), ratio=0.95, keep_recent=4
        ),
    )
    for i in range(3):
        await session.run_turn(f"q{i}", lambda _: asyncio.sleep(0), sender="owner")
    assert any("WELCOME" in str(m["content"]) for m in await store.load("t"))

    await session.compact()
    # The summary saw the saved block, and it is folded, not pinned.
    summary_request = provider.calls[-1]
    assert any("WELCOME" in str(m.get("content")) for m in summary_request)
    persisted = await store.load("t")
    assert persisted[0]["content"].startswith(NOTE_PREFIX + "folded note")
    assert not any("<hook" in str(m.get("content")) for m in persisted)
    assert not any("<hook" in str(m.get("content")) for m in session._messages)


async def test_session_force_compact_reports_nothing_to_compact(
    store: MessageStore,
) -> None:
    await store.ensure_session("t", "cli")
    provider = FakeProvider([])
    session = Session(
        thread_key="t",
        provider=provider,
        tools=ToolRegistry(),
        store=store,
        model="m",
        system_prompt="s",
        history=[],
        turn_semaphore=asyncio.Semaphore(1),
        compactor=Compactor(
            provider, "m", FixedWindow(10_000_000), ratio=0.95, keep_recent=4
        ),
    )
    assert (await session.compact()).message == "nothing to compact"
    assert provider.calls == []


async def test_overhead_counts_toward_the_threshold_and_announces_the_run() -> None:
    messages = chat(10)
    used = estimate_tokens(messages)
    compactor = Compactor(
        FakeProvider([text_turn("note")]),
        "m",
        FixedWindow(used * 2),
        ratio=1.0,
        keep_recent=4,
    )
    started: list[bool] = []

    async def on_start() -> None:
        started.append(True)

    # The transcript alone sits at half the window: not due.
    assert await compactor.compact(messages, system="s", on_start=on_start) is None
    assert started == []
    # The system prompt and tool specs are sent too, and tip it over.
    compacted = await compactor.compact(
        messages, system="s", on_start=on_start, overhead=used
    )
    assert compacted is not None and started == [True]


async def test_usage_reports_transcript_plus_overhead_against_the_ratio() -> None:
    messages = chat(2)
    compactor = Compactor(FakeProvider([]), "m", FixedWindow(1000), ratio=0.5)
    used, limit = await compactor.usage(messages, overhead=7)
    assert used == estimate_tokens(messages) + 7
    assert (limit.tokens, limit.window, limit.source, limit.asked) == (
        500,
        1000,
        "ratio",
        None,
    )


async def test_the_shipped_default_is_300k_when_no_ratio_or_number_is_set() -> None:
    compactor = Compactor(FakeProvider([]), "m", FixedWindow(10_000_000))
    _, limit = await compactor.usage(chat(2))
    assert (limit.tokens, limit.source, limit.asked) == (300_000, "default", 300_000)


async def test_the_shipped_default_is_capped_at_95_percent_of_a_small_window() -> None:
    compactor = Compactor(FakeProvider([]), "m", FixedWindow(100_000))
    _, limit = await compactor.usage(chat(2))
    assert (limit.tokens, limit.safe) == (95_000, 95_000)


async def test_a_ratio_other_than_the_shipped_one_still_decides() -> None:
    compactor = Compactor(FakeProvider([]), "m", FixedWindow(1_000_000), ratio=0.95)
    _, limit = await compactor.usage(chat(2))
    assert (limit.tokens, limit.source, limit.asked) == (950_000, "ratio", None)


async def test_a_ratio_is_held_to_95_percent_too() -> None:
    compactor = Compactor(FakeProvider([]), "m", FixedWindow(1_000_000), ratio=1.0)
    _, limit = await compactor.usage(chat(2))
    assert (limit.tokens, limit.source) == (950_000, "ratio")


async def test_a_default_number_beats_the_ratio() -> None:
    compactor = Compactor(
        FakeProvider([]),
        "m",
        FixedWindow(1_000_000),
        ratio=0.95,
        limit=20_000,
    )
    _, limit = await compactor.usage(chat(2))
    assert (limit.tokens, limit.source, limit.asked) == (20_000, "default", 20_000)


@pytest.mark.parametrize(
    ("window", "tokens"), [(1_000_000, 400_000), (200_000, 80_000)]
)
async def test_a_default_share_follows_the_window_and_beats_the_ratio(
    window: int, tokens: int
) -> None:
    compactor = Compactor(
        FakeProvider([]), "m", FixedWindow(window), ratio=0.95, limit=0.4
    )
    _, limit = await compactor.usage(chat(2))
    assert (limit.tokens, limit.source) == (tokens, "default")
    assert (limit.asked, limit.share) == (tokens, 0.4)


async def test_a_chats_own_share_is_capped_and_raised_like_a_number() -> None:
    compactor = Compactor(FakeProvider([]), "m", FixedWindow(1_000_000))
    _, high = await compactor.usage(chat(2), own_limit=1.0)
    assert (high.tokens, high.asked, high.source) == (950_000, 1_000_000, "chat")
    _, low = await compactor.usage(chat(2), own_limit=0.001)
    assert (low.tokens, low.asked) == (low.floor, 1000)


async def test_a_chats_own_number_beats_the_default() -> None:
    compactor = Compactor(FakeProvider([]), "m", FixedWindow(1_000_000), limit=20_000)
    _, limit = await compactor.usage(chat(2), own_limit=30_000)
    assert (limit.tokens, limit.source, limit.asked) == (30_000, "chat", 30_000)


async def test_a_limit_above_95_percent_of_the_window_is_capped() -> None:
    compactor = Compactor(FakeProvider([]), "m", FixedWindow(100_000))
    _, limit = await compactor.usage(chat(2), own_limit=500_000)
    assert (limit.tokens, limit.asked, limit.safe) == (95_000, 500_000, 95_000)


async def test_a_limit_below_the_floor_is_raised_to_it_in_thousands() -> None:
    compactor = Compactor(
        FakeProvider([]), "m", FixedWindow(10_000_000), note_max_tokens=10
    )
    _, limit = await compactor.usage(chat(20), own_limit=1)
    assert limit.asked == 1
    assert limit.tokens == limit.floor
    assert limit.floor > 1 and limit.floor % 1000 == 0


async def test_a_leading_note_is_not_counted_twice_in_the_floor() -> None:
    # The old note is replaced by the new one, which note_max_tokens already sizes.
    note = {"role": "system", "content": NOTE_PREFIX + "x" * 40_000}
    compactor = Compactor(
        FakeProvider([]), "m", FixedWindow(10_000_000), note_max_tokens=10
    )
    _, limit = await compactor.usage([note, *chat(2)], own_limit=1)
    assert limit.floor < 5_000


async def test_a_lower_own_limit_makes_the_next_compact_run() -> None:
    messages = chat(20)
    provider = FakeProvider([text_turn("note")])
    compactor = Compactor(
        provider, "m", FixedWindow(10_000_000), note_max_tokens=10, keep_recent=4
    )
    assert await compactor.compact(messages, system="s") is None
    assert await compactor.compact(messages, system="s", own_limit=1) is not None


async def test_session_learns_its_overhead_from_the_reported_prompt_size(
    store: MessageStore,
) -> None:
    await store.ensure_session("t", "cli")
    reported = Usage(prompt_tokens=50_000, completion_tokens=10)
    provider = FakeProvider([[Completion(text="hi", usage=reported)]])
    session = Session(
        thread_key="t",
        provider=provider,
        tools=ToolRegistry(),
        store=store,
        model="m",
        system_prompt="s",
        history=[],
        turn_semaphore=asyncio.Semaphore(1),
        compactor=Compactor(provider, "m", FixedWindow(1_000_000)),
    )
    await session.run_turn("q", lambda _: asyncio.sleep(0), sender="owner")
    # Whatever the provider counted beyond the transcript is overhead now.
    expected = 50_000 - estimate_tokens(session._messages[:-1])
    assert session._overhead == expected
    assert f"~{(estimate_tokens(session._messages) + expected) // 1000}k" in (
        await session.context()
    )
