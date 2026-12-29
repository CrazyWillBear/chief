"""The pool tells a parent's status page when one of its runs starts or ends."""

from pathlib import Path

from tests.fakes import FakeProvider, text_turn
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
