"""Store-level behavior that the index tests do not reach."""

from pathlib import Path

from chief_obsidian_memory import store
from chief_obsidian_memory.chunk import Chunk


def test_nearest_skips_rows_without_a_distance_for_a_zero_vector(
    tmp_path: Path,
) -> None:
    conn = store.connect(tmp_path / "s.db")
    store.reset(conn, 3, "m")
    store.insert_note(
        conn, "a.md", [Chunk("a.md", "H", "text")], [[1.0, 0.0, 0.0]], 1.0, "d"
    )
    assert store.nearest(conn, [1.0, 0.0, 0.0], 3)[0][0] == "a.md"
    assert store.nearest(conn, [0.0, 0.0, 0.0], 3) == []


def test_a_skipped_note_takes_no_slot_in_either_half(tmp_path: Path) -> None:
    conn = store.connect(tmp_path / "s.db")
    store.reset(conn, 2, "m")
    for number in range(20):
        # The skipped notes are the closest, and match the word as well.
        for rel, vector in (("theirs", [1.0, 0.0]), ("mine", [0.6, 0.8])):
            rel = f"{rel}/{number}.md"
            store.insert_note(conn, rel, [Chunk(rel, "H", "tea")], [vector], 1.0, "d")

    def skip(rel: str) -> bool:
        return rel.startswith("theirs/")

    for rows in (
        store.nearest(conn, [1.0, 0.0], 5, skip),
        store.matching(conn, "tea", 5, skip),
    ):
        assert len(rows) == 5
        assert all(row[0].startswith("mine/") for row in rows)
    assert store.nearest(conn, [1.0, 0.0], 5)[0][0].startswith("theirs/")
