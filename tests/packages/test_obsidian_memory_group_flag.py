"""``TurnContext.is_group``: the header label and the owner-only body gate."""

from datetime import date
from pathlib import Path
from typing import Any

import pytest
from chief_obsidian_memory import judge
from chief_obsidian_memory.config import MemorySettings
from chief_obsidian_memory.judge import turn_header
from sqlalchemy.ext.asyncio import AsyncEngine

from chief.adapters.base import Message
from chief.hooks import TurnContext
from tests.adapters.test_imessage import Harness
from tests.fakes import FakeProvider, text_turn
from tests.packages.test_obsidian_memory_ambient import _context, _hook

DAY = date(2026, 12, 6)
S = MemorySettings(ambient_threads=("gc",))


def test_header_group_flag_wins_for_every_sender() -> None:
    assert "group chat" in turn_header("owner", "g", S, DAY, is_group=True)
    assert "group chat" in turn_header("+1555", "g", S, DAY, is_group=True)
    assert "group chat" in turn_header("system", "g", S, DAY, is_group=True)
    stranger = turn_header("+1555", "g", S, DAY, is_group=True)
    assert "contact chat" not in stranger and "+1555" in stranger


def test_header_direct_stranger_is_contact_chat() -> None:
    assert "contact chat" in turn_header("+1555", "+1555", S, DAY, is_group=False)


def test_header_direct_flag_overrides_ambient_threads_fallback() -> None:
    # A known one-to-one thread is never a group, even if listed as ambient.
    out = turn_header("system", "gc", S, DAY, is_group=False)
    assert "group chat" not in out and "system wake" in out


def test_header_none_keeps_the_ambient_fallback() -> None:
    assert "group chat" in turn_header("system", "gc", S, DAY, is_group=None)
    assert "group chat" not in turn_header("system", "other", S, DAY)
    assert "contact chat" in turn_header("+1555", "x", S, DAY)
    assert "owner chat" in turn_header("owner", "x", S, DAY)


def test_turn_context_defaults_to_unknown() -> None:
    assert TurnContext("x", [], "owner", "web:main", "web").is_group is None


async def test_imessage_rows_carry_the_group_flag(tmp_path: Path) -> None:
    harness = Harness(tmp_path)
    harness.store.add_message("+1555", "to all", group=True)
    harness.store.add_message("+1555", "to chief")
    adapter = harness.adapter()
    await adapter.poll_once()
    await adapter.drain()
    flags = {m.text: m.is_group for m in harness.delivered}
    assert flags == {"to all": True, "to chief": False}


def test_other_adapters_messages_default_unknown() -> None:
    assert Message("web", "owner", "web:main", "hi").is_group is None


@pytest.fixture
def captured(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
    calls: list[dict[str, Any]] = []

    async def fake(
        _classifier: Any, transcript: str, *_a: Any, allow_bodies: bool, **_k: Any
    ) -> str:
        calls.append({"bodies": allow_bodies, "header": transcript.splitlines()[0]})
        return "BLOCK"

    monkeypatch.setattr(judge, "run_judge", fake)
    return calls


async def _fire(
    vault: Path, tmp_path: Path, engine: AsyncEngine, turn: TurnContext, **cfg: Any
) -> str | None:
    recall = _hook(
        _context(
            FakeProvider([text_turn("RELEVANT")] * 8),
            vault,
            tmp_path / "d",
            engine,
            **cfg,
        )
    )
    result: str | None = await recall(turn)
    return result


@pytest.mark.parametrize(
    ("is_group", "bodies", "label"),
    [
        (None, True, "owner chat"),  # unknown: unchanged owner behaviour
        (False, True, "owner chat"),
        (True, False, "group chat"),  # the hole: owner in a group, pointers only
    ],
)
async def test_owner_bodies_only_outside_group_chats(
    vault: Path,
    tmp_path: Path,
    engine: AsyncEngine,
    captured: list[dict[str, Any]],
    is_group: bool | None,
    bodies: bool,
    label: str,
) -> None:
    turn = TurnContext("the roof leaks", [], "owner", "gc:1", "imessage", is_group)
    await _fire(vault, tmp_path, engine, turn)
    assert len(captured) == 1
    assert captured[0]["bodies"] is bodies and label in captured[0]["header"]


async def test_pinned_notes_never_enter_an_owner_group_turn(
    vault: Path, tmp_path: Path, engine: AsyncEngine
) -> None:
    (vault / "now.md").write_text("# Now\nCurrently renovating the garage.\n")
    cfg = {"pinned_notes": ["now.md"], "ambient_n": 1000}
    direct = TurnContext("hello", [], "owner", "gc:1", "imessage", False)
    group = TurnContext("hello", [], "owner", "gc:1", "imessage", True)
    unknown = TurnContext("hello", [], "owner", "gc:1", "imessage", None)
    got = await _fire(vault, tmp_path, engine, direct, **cfg)
    assert got is not None and "renovating the garage" in got
    got = await _fire(vault, tmp_path, engine, unknown, **cfg)
    assert got is not None and "renovating the garage" in got
    got = await _fire(vault, tmp_path, engine, group, **cfg)
    assert got is None or "renovating the garage" not in got
