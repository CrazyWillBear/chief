"""Pinned notes: owner-only injection, caps, and failure isolation in the hook."""

import sqlite3
from pathlib import Path
from typing import Any

import pytest
from chief_obsidian_memory import embedding, hook
from chief_obsidian_memory.config import MemorySettings
from chief_obsidian_memory.pinned import pinned_block
from sqlalchemy.ext.asyncio import AsyncEngine

from chief.hooks import TurnContext
from tests.fakes import FakeProvider, text_turn
from tests.packages.test_obsidian_memory_ambient import _context, _hook, _owner


@pytest.fixture(autouse=True)
def _warm_model(embedder: Any) -> Any:
    embedding._MODEL_CACHE["minishlab/potion-base-8M"] = embedder
    yield
    embedding._MODEL_CACHE.clear()


def test_pinned_settings_defaults_and_overrides() -> None:
    defaults = MemorySettings.from_config(None)
    assert defaults.pinned_notes == () and defaults.pinned_cap_tokens == 800
    custom = MemorySettings.from_config({"pinned_notes": ["a.md"]})
    assert custom.pinned_notes == ("a.md",)


def _pinned_cfg(vault: Path) -> dict[str, Any]:
    (vault / "now.md").write_text("# Now\nCurrently renovating the garage.\n")
    return {
        "pinned_notes": ["now.md", "missing.md", "../outside.md"],
        "ambient_n": 1000,
    }


async def test_pinned_notes_ride_every_owner_turn_ahead_of_recall(
    vault: Path, tmp_path: Path, engine: AsyncEngine
) -> None:
    judge = FakeProvider([text_turn("RELEVANT")] * 32)
    recall = _hook(
        _context(judge, vault, tmp_path / "data", engine, **_pinned_cfg(vault))
    )
    first = await recall(_owner("the roof leaks in the rain"))
    assert first is not None and "renovating the garage" in first
    assert "roof.md" in first and first.index("now.md") < first.index("roof.md")
    second = await recall(_owner("anything"))  # off the ambient cadence
    assert second is not None and "renovating the garage" in second
    assert "roof.md" not in second
    assert "missing.md" not in second and "outside" not in second


async def test_pinned_notes_never_reach_strangers_or_unlisted_wakes(
    vault: Path, tmp_path: Path, engine: AsyncEngine
) -> None:
    judge = FakeProvider([text_turn("RELEVANT")] * 32)
    cfg = _pinned_cfg(vault) | {"ambient_threads": ["gc:1"]}
    recall = _hook(_context(judge, vault, tmp_path / "data", engine, **cfg))
    assert await recall(TurnContext("x", [], "+1555", "gc:1", "imessage")) is None
    assert await recall(TurnContext("x", [], "system", "cron:x", None)) is None
    wake = await recall(TurnContext("the roof leaks", [], "system", "gc:1", "imessage"))
    # An allowed ambient wake gets pointers, never the pinned block.
    assert wake is not None and "roof.md" in wake
    assert "renovating the garage" not in wake and "Pinned" not in wake


@pytest.mark.parametrize(
    "error",
    [
        sqlite3.OperationalError("database is locked"),
        RuntimeError("boom"),
        ValueError("bad"),
    ],
)
async def test_any_recall_error_still_delivers_the_pinned_block(
    vault: Path,
    tmp_path: Path,
    engine: AsyncEngine,
    monkeypatch: pytest.MonkeyPatch,
    error: Exception,
) -> None:
    def broken(*_args: Any) -> None:
        raise error

    monkeypatch.setattr(hook, "_fetch_candidates", broken)
    judge = FakeProvider([text_turn("RELEVANT")] * 32)
    cfg = _pinned_cfg(vault) | {"ambient_n": 1}
    recall = _hook(_context(judge, vault, tmp_path / "data", engine, **cfg))
    out = await recall(_owner("the roof leaks"))
    assert out is not None and "renovating the garage" in out


async def test_pinned_failure_still_delivers_recall(
    vault: Path,
    tmp_path: Path,
    engine: AsyncEngine,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def broken(*_args: Any) -> None:
        raise RuntimeError("unreadable")

    monkeypatch.setattr(hook, "pinned_block", broken)
    judge = FakeProvider([text_turn("RELEVANT")] * 32)
    cfg = _pinned_cfg(vault) | {"ambient_n": 1}
    recall = _hook(_context(judge, vault, tmp_path / "data", engine, **cfg))
    out = await recall(_owner("the roof leaks in the rain"))
    assert out is not None and "roof.md" in out


def test_pinned_notes_share_the_cap_instead_of_dropping_later_ones(
    tmp_path: Path,
) -> None:
    (tmp_path / "big.md").write_text("big " * 5000)
    (tmp_path / "late.md").write_text("late note survives")
    settings = MemorySettings(pinned_notes=("big.md", "late.md"), pinned_cap_tokens=200)
    out = pinned_block(tmp_path, settings, lambda _rel: False)
    assert out is not None and "late note survives" in out
    assert len(out) <= 200 * 4 + 1


async def test_pinned_cap_truncates(
    vault: Path, tmp_path: Path, engine: AsyncEngine
) -> None:
    (vault / "now.md").write_text("word " * 1000)
    cfg = {"pinned_notes": ["now.md"], "pinned_cap_tokens": 10, "ambient_n": 1000}
    recall = _hook(
        _context(
            FakeProvider([text_turn("IRRELEVANT")] * 32),
            vault,
            tmp_path / "data",
            engine,
            **cfg,
        )
    )
    out = await recall(_owner("hello"))
    assert out is not None and "word " * 20 not in out


def test_a_link_swapped_in_after_the_check_is_not_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    vault = tmp_path / "vault"
    vault.mkdir()
    note = vault / "now.md"
    note.write_text("standing context")
    secret = tmp_path / "key"
    secret.write_text("sk-hidden")
    is_file = Path.is_file

    def check_then_swap(path: Path) -> bool:
        answer = is_file(path)
        if path == note:
            note.unlink()
            note.symlink_to(secret)
        return answer

    monkeypatch.setattr(Path, "is_file", check_then_swap)

    settings = MemorySettings.from_config({"pinned_notes": ["now.md"]})

    assert pinned_block(vault, settings, lambda _rel: False) is None
