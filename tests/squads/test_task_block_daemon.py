"""The open-tasks block through the real daemon: which turns carry it, and where.

Like ``test_tasks_daemon``, only the model and the device transports are fakes.
"""

import json
from pathlib import Path
from typing import Any

from chief.boot.app import App
from tests.fakes import FakeProvider, text_turn
from tests.squads.test_board_daemon import (
    IS,
    LEAD,
    A,
    B,
    provider_for,
    settled,
    squad_of_three,
    turn,
)
from tests.squads.test_squad_daemon import on_web
from tests.squads.test_tasks_daemon import tool

OPENS = "<squad_tasks>"
Call = list[dict[str, Any]]


def calls_of(provider: FakeProvider, thread: str) -> list[Call]:
    """Every model call a thread's turns made."""
    return [c for c in provider.calls if IS[thread] in str(c[0]["content"])]


def block_in(call: Call) -> tuple[int, str]:
    """Where a call's one open-tasks block is, and what it says."""
    [(at, text)] = [
        (i, str(m["content"])) for i, m in enumerate(call) if OPENS in str(m)
    ]
    assert at > 0, "the block is in the system prompt"
    return at, text


async def saved(app: App, *threads: str) -> str:
    return "".join([json.dumps(await app.store.load(thread)) for thread in threads])


async def test_turns_nobody_typed_carry_the_block_just_before_what_opens_them(
    tmp_path: Path, sock_path: Path
) -> None:
    provider = provider_for(
        {
            LEAD: [
                tool("create", name="draft", assignees=[A]),
                *[text_turn("ok") for _ in range(4)],
            ],
            A: [text_turn("working"), text_turn("still")],
        }
    )
    async with squad_of_three(tmp_path, sock_path, provider) as app:
        await turn(app, LEAD, "FIRST")
        first, _, *woken = calls_of(provider, LEAD)
        assert OPENS not in str(first)  # nothing was open as it started
        [mailed] = calls_of(provider, A)
        at, text = block_in(mailed)
        assert "#1 [todo] draft (a)" in text and at == len(mailed) - 2
        assert "Task #1 is ready for you" in str(mailed[-1]["content"])

        # A stopped with its task open: a notice, then a reminder, wake the leader.
        for call, opener in zip(
            woken, ["Member web:a stopped", "Nothing"], strict=True
        ):
            at, text = block_in(call)
            assert "#1 [todo] draft (a)" in text and at == len(call) - 2
            assert opener in str(call[-1]["content"])

        await turn(app, A, "SCHEDULED look again")
        at, _ = block_in(scheduled := calls_of(provider, A)[-1])
        assert at == len(scheduled) - 2
        assert "SCHEDULED" in str(scheduled[-1]["content"])
        assert OPENS not in await saved(app, LEAD, A)


async def test_a_compacted_member_is_told_its_open_task_on_its_next_turn(
    tmp_path: Path, sock_path: Path
) -> None:
    provider = provider_for(
        {
            LEAD: [
                tool("create", name="draft", assignees=[A]),
                *[text_turn("ok") for _ in range(4)],
            ],
            A: [
                text_turn("working"),
                text_turn("still"),
                text_turn("the note"),  # the compaction's summary
                text_turn("next"),
            ],
        }
    )
    overrides = {"compaction_keep_chat": 1, "compaction_keep_recent": 1}
    async with squad_of_three(tmp_path, sock_path, provider, **overrides) as app:
        await turn(app, LEAD)
        await turn(app, A, "more")
        assert "compacted" in await on_web(app, "/compact", A)
        await turn(app, A, "next")
        assert "draft (a)" in block_in(calls_of(provider, A)[-1])[1]


async def test_a_note_reaches_the_leaders_next_turn_and_no_system_prompt(
    tmp_path: Path, sock_path: Path
) -> None:
    provider = provider_for(
        {
            LEAD: [
                tool("create", name="draft", assignees=[A]),
                tool("update", number=1, note="from the leader"),
                *[text_turn("ok") for _ in range(6)],
            ],
            A: [
                tool("update", number=1, note="halfway"),
                *[text_turn("working") for _ in range(2)],
            ],
        }
    )
    async with squad_of_three(tmp_path, sock_path, provider) as app:
        await turn(app, LEAD)
        await on_web(app, "/squad tasks site edit 1 --note use-blue")
        await settled(app)
        await turn(app, LEAD, "next")
        _, text = block_in(calls_of(provider, LEAD)[-1])
        assert all(note in text for note in ("from the leader", "halfway", "use-blue"))
        await turn(app, A, "next")
        _, text = block_in(calls_of(provider, A)[-1])
        assert "from the leader" in text and "use-blue" in text
        assert "halfway" not in text
        # Unchanged within the turn that wrote a note, and by every later one.
        for thread in (LEAD, A):
            systems = {str(call[0]["content"]) for call in calls_of(provider, thread)}
            assert len(systems) == 1


async def test_new_tasks_leave_the_system_prompt_byte_identical(
    tmp_path: Path, sock_path: Path
) -> None:
    provider = provider_for(
        {
            LEAD: [
                tool("create", name="draft"),
                tool("create", name="review", assignees=[B]),
                *[text_turn("ok") for _ in range(6)],
            ],
            B: [text_turn("on it")],
        }
    )
    async with squad_of_three(tmp_path, sock_path, provider) as app:
        await turn(app, LEAD)
        await on_web(app, "/squad tasks site add extra")
        await settled(app)
        await turn(app, LEAD, "next")
        calls = calls_of(provider, LEAD)
        assert "extra" in block_in(calls[-1])[1]
        assert len({str(call[0]["content"]) for call in calls}) == 1
