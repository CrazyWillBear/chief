"""The pool tells a parent's status page when one of its runs starts or ends."""

import asyncio
from pathlib import Path
from typing import Any

import pytest

from tests.fakes import FakeProvider, text_turn, tool_turn
from tests.subagents.test_subagent_instructions import RESEARCHER, make_pool
from tests.subagents.test_subagents_async import until


async def test_a_run_is_announced_to_its_parent_at_start_and_at_end(
    tmp_path: Path,
) -> None:
    seen: list[str] = []
    subagents = make_pool(tmp_path, FakeProvider([text_turn("done")]), lambda: "")
    subagents.set_on_change(seen.append)
    await subagents.spawn("cli:a", "cli", RESEARCHER, "dig in")
    assert seen == ["cli:a"]
    try:
        await until(lambda: len(seen) == 2)
    finally:
        await subagents.aclose()
    assert seen == ["cli:a", "cli:a"]


@pytest.mark.parametrize(
    "turn", [text_turn("x" * 2000), tool_turn("finish", {"result": "x" * 2000})]
)
async def test_an_ended_run_keeps_only_what_its_row_shows(
    tmp_path: Path, turn: list[Any]
) -> None:
    subagents = make_pool(tmp_path, FakeProvider([turn]), lambda: "")
    await subagents.spawn("cli:a", "cli", RESEARCHER, "dig in", wait=True)
    await until(lambda: not subagents.live(ending=True))
    [run] = subagents.listed("cli:a")
    shown = "x" * 500 + "…"
    assert run.messages == [{"role": "assistant", "content": shown}]
    assert (run.last_message(), run.finished_result) == (shown, None)


async def test_a_chat_lists_the_newest_fifty_ended_runs_and_those_still_open(
    tmp_path: Path,
) -> None:
    provider = FakeProvider([text_turn("done") for _ in range(52)])
    provider.route("HELD", [text_turn("done")], hold=asyncio.Event())
    subagents = make_pool(tmp_path, provider, lambda: "", slots=2)
    asking: set[str] = set()
    subagents.set_asking(lambda: asking)

    def tasks() -> list[str]:
        return [run.task for run in subagents.listed("cli:a")]

    await subagents.spawn("cli:a", "cli", RESEARCHER, "HELD")
    for n in range(52):
        await subagents.spawn("cli:a", "cli", RESEARCHER, str(n), wait=True)
        await until(lambda: len(subagents.live(ending=True)) == 1)
        if n == 0:
            asking.add(subagents.listed("cli:a")[1].id)
    # 0 waits on an OK, so 1 is the one over the fifty.
    assert tasks() == ["HELD", "0", *map(str, range(2, 52))]

    asking.clear()
    subagents.trim("cli:a")
    assert tasks() == ["HELD", *map(str, range(2, 52))]
    await subagents.aclose()


async def test_a_group_rename_is_announced_to_each_chat_that_shows_it(
    tmp_path: Path,
) -> None:
    provider = FakeProvider([text_turn("done"), text_turn("done")])
    subagents = make_pool(tmp_path, provider, lambda: "")
    for chat, group in (("cli:a", "old"), ("cli:b", "other")):
        await subagents.spawn(
            chat, "cli", RESEARCHER, "dig in", wait=True, groups=([group],)
        )
    await until(lambda: not subagents.live(ending=True))
    seen: list[str] = []
    subagents.set_on_update(seen.append)
    subagents.rename_group("old", "new")
    assert seen == ["cli:a"]
    assert subagents.listed("cli:a")[0].tool_lists() == ["new"]
