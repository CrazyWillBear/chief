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
