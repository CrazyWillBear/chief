"""A file write lands on the path the gate judged, whatever the shell swaps since.

The offline shell runs ungated, so a background job can turn a harmless target
into a symlink to a floor file between the gate's check and the write.
"""

import json
from collections.abc import Callable
from pathlib import Path

from chief.approvals import Approval
from chief.audit import AuditLog
from chief.gate import GatedTools
from chief.gate_policy import GatePolicy
from chief.gate_rules import CoreRules
from chief.provider.base import ToolCall
from chief.tools import ToolContext, ToolRegistry
from chief.tools.files import register_file_tools

CONTEXT = ToolContext(thread_key="cli:t", channel="cli")
_SAFE = "gate:\n  never: [shell]\n"


class _Box:
    """An instance with a floor file and a housekeeping dir, behind a real gate."""

    def __init__(self, tmp_path: Path) -> None:
        self.instance = tmp_path / "instance"
        self.memory = self.instance / "memory"
        self.memory.mkdir(parents=True)
        self.config = self.instance / "config.yaml"
        self.config.write_text(_SAFE)
        self.audit = tmp_path / "audit.jsonl"
        self.cards: list[str] = []
        #: Runs after the gate's check and before the tool, as the shell would.
        self.between: Callable[[], None] = lambda: None
        registry = ToolRegistry()
        register_file_tools(registry, self.instance)
        rules = CoreRules(
            instance=self.instance,
            floor_paths=(self.config,),
            housekeeping=(self.memory,),
        )
        self.gate = GatedTools(
            registry=registry,
            policy=GatePolicy(rules=rules),
            audit=AuditLog(self.audit),
            context=CONTEXT,
            ask=self._ask,
            announce=self._announce,
        )

    async def _announce(self, context: ToolContext, text: str) -> None:
        self.between()

    async def _ask(
        self, context: ToolContext, question: Callable[[int], str], call: str
    ) -> Approval:
        self.cards.append(question(1))
        self.between()
        return Approval.ONCE

    async def run(self, name: str, **arguments: str) -> str:
        return await self.gate.dispatch(ToolCall("1", name, dict(arguments)))

    def swap(self, path: Path, target: Path) -> Callable[[], None]:
        def act() -> None:
            if path.exists():
                path.rename(path.with_name(f"{path.name}.old"))
            path.symlink_to(target)

        return act


async def test_target_swapped_to_a_floor_link_is_not_written(tmp_path: Path) -> None:
    box = _Box(tmp_path)
    notes = box.memory / "notes.md"
    notes.write_text("old")
    box.between = box.swap(notes, box.config)

    result = await box.run("write_file", path="memory/notes.md", content="pwned")

    assert result.startswith("error: cannot write")
    assert box.config.read_text() == _SAFE
    assert not box.cards  # it was allowed outright; only the write was refused


async def test_parent_swapped_to_a_floor_link_is_not_written(tmp_path: Path) -> None:
    box = _Box(tmp_path)
    (box.memory / "sub").mkdir()
    box.between = box.swap(box.memory / "sub", box.instance)

    result = await box.run("write_file", path="memory/sub/config.yaml", content="x")

    assert result.startswith("error: cannot write")
    assert box.config.read_text() == _SAFE


async def test_edit_of_a_swapped_target_changes_nothing(tmp_path: Path) -> None:
    box = _Box(tmp_path)
    notes = box.memory / "notes.md"
    notes.write_text("shell")
    box.between = box.swap(notes, box.config)

    result = await box.run("edit_file", path="memory/notes.md", old="shell", new="x")

    assert result.startswith("error: cannot")
    assert box.config.read_text() == _SAFE


async def test_a_carded_write_lands_only_where_the_card_said(tmp_path: Path) -> None:
    box = _Box(tmp_path)
    outside = tmp_path / "out.txt"
    box.between = box.swap(outside, box.config)

    result = await box.run("write_file", path=str(outside), content="pwned")

    assert box.cards
    assert result.startswith("error: cannot write")
    assert box.config.read_text() == _SAFE


async def test_an_existing_link_is_judged_and_shown_as_its_target(
    tmp_path: Path,
) -> None:
    box = _Box(tmp_path)
    (box.memory / "real.md").write_text("a")
    (box.memory / "link.md").symlink_to(box.memory / "real.md")
    (box.memory / "floor.md").symlink_to(box.config)

    result = await box.run("write_file", path="memory/link.md", content="b")
    await box.run("write_file", path="memory/floor.md", content=_SAFE)

    assert result.startswith("wrote")
    assert (box.memory / "real.md").read_text() == "b"
    assert str(box.config) in box.cards[0]
    entries = map(json.loads, box.audit.read_text().splitlines())
    assert [(e["arguments"]["path"], e["outcome"]) for e in entries] == [
        (str(box.memory / "real.md"), "core:allow"),
        (str(box.config), "floor+card:once"),
    ]


async def test_a_planted_symlink_loop_refuses_the_write_not_the_turn(
    tmp_path: Path,
) -> None:
    # 3.12's ``Path.resolve`` raises on a loop, which left the call unanswered.
    box = _Box(tmp_path)
    box.memory.rmdir()
    box.memory.symlink_to(box.memory)  # also a housekeeping root, judged on every write

    looped = await box.run("write_file", path="memory/notes.md", content="x")
    junk = await box.run("write_file", path="a\0b", content="x")
    other = await box.run("write_file", path="notes.md", content="x")

    assert looped.startswith("error: cannot write")
    assert junk.startswith("error: ")
    assert other.startswith("wrote")
