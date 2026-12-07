"""Backup-file exclusion: default globs, mixed prefixes, and the index sweep."""

from pathlib import Path

from chief_obsidian_memory.chunk import in_scope
from chief_obsidian_memory.config import MemorySettings
from chief_obsidian_memory.heal import IndexedNote, sweep_plan


def test_default_exclude_skips_backup_files_but_not_normal_notes() -> None:
    settings = MemorySettings()
    assert not in_scope("people/ann.bak.md", settings)
    assert not in_scope("notes/draft.md.bak", settings)
    assert not in_scope("templates/x.md", settings)
    assert in_scope("people/ann.md", settings)
    assert in_scope("notes/backup-plan.md", settings)
    assert in_scope("people/foo.bakery.md", settings)


def test_exclude_prefixes_and_globs_mix() -> None:
    settings = MemorySettings(exclude=("private/", "*.tmp.md", "daily/*-scratch.md"))
    assert not in_scope("private/a.md", settings)
    assert not in_scope("a/b.tmp.md", settings)
    assert not in_scope("daily/x-scratch.md", settings)
    assert in_scope("daily/x.md", settings)


def test_sweep_drops_an_indexed_note_that_is_now_excluded(tmp_path: Path) -> None:
    (tmp_path / "ann.bak.md").write_text("old")
    (tmp_path / "ann.md").write_text("new")
    indexed = {
        "ann.bak.md": IndexedNote(mtime=1e12, content_hash="x"),
        "ann.md": IndexedNote(mtime=1e12, content_hash="x"),
    }
    _, to_delete = sweep_plan(tmp_path, MemorySettings(), indexed)
    assert to_delete == ["ann.bak.md"]
