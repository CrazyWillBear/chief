"""Gate payload context: incoming cap, plain-text transcript, header, note meta."""

from datetime import date
from pathlib import Path

from chief_obsidian_memory.config import MemorySettings
from chief_obsidian_memory.judge import (
    _INCOMING_CHARS,
    _MESSAGE_CHARS,
    _payload,
    format_transcript,
    note_meta,
    turn_header,
)
from chief_obsidian_memory.retrieval import SearchHit


def test_incoming_turn_has_its_own_larger_cap() -> None:
    out = format_transcript([], "u" * 1500, MemorySettings())
    assert "u" * 1500 in out  # past the 500 per-message cap, kept whole
    big = format_transcript([], "u" * 50_000, MemorySettings())
    assert "u" * (_INCOMING_CHARS + 1) not in big and "…" in big
    assert _INCOMING_CHARS > _MESSAGE_CHARS


def test_transcript_skips_tool_calls_and_results() -> None:
    messages = [
        {"role": "user", "content": "hello there"},
        {"role": "assistant", "content": None, "tool_calls": [{"id": "1"}]},
        {"role": "tool", "tool_call_id": "1", "content": "TOOLOUTPUT"},
        {"role": "assistant", "content": "done"},
    ]
    out = format_transcript(messages, "now", MemorySettings())
    assert "TOOLOUTPUT" not in out and "None" not in out
    assert out.splitlines()[1:] == [
        "user: hello there",
        "assistant: done",
        "user (incoming): now",
    ]


def test_window_counts_only_plain_text_messages() -> None:
    messages = [{"role": "user", "content": f"m{i}"} for i in range(3)]
    noise = [{"role": "tool", "content": "x"}] * 10
    out = format_transcript(messages + noise, "n", MemorySettings(window=2))
    assert "m0" not in out and "m1" in out and "m2" in out


def test_list_content_extracts_text_parts_not_repr() -> None:
    content = [
        {"type": "text", "text": "first"},
        {"type": "tool_use", "id": "t", "name": "shell", "input": {"c": "ls"}},
        {"type": "tool_result", "tool_use_id": "t", "content": "SECRET"},
        {"type": "text", "text": "second"},
    ]
    out = format_transcript(
        [{"role": "assistant", "content": content}], "x", MemorySettings()
    )
    assert "assistant: first\nsecond" in out
    assert "tool_use" not in out and "SECRET" not in out and "{'" not in out


def test_header_names_date_thread_kind_and_sender() -> None:
    day = date(2026, 12, 6)
    s = MemorySettings(ambient_threads=("gc",))
    owner = turn_header("owner", "web:main", s, day)
    assert "2026-12-06" in owner and "owner chat" in owner
    assert "group chat" in turn_header("system", "gc", s, day)
    wake = turn_header("system", "other", s, day)
    assert "system wake" in wake and "group chat" not in wake
    for thread in ("gc", "other"):
        assert turn_header("peer", thread, s, day) == turn_header(
            "system", thread, s, day
        )
    contact = turn_header("+15551234567", "ben-convo", s, day)
    assert "contact chat" in contact and "+15551234567" in contact


def test_header_leads_the_transcript() -> None:
    out = format_transcript([], "hi", MemorySettings(), "HEADER LINE")
    assert out.splitlines()[0] == "HEADER LINE"


def test_note_meta_uses_h1_and_mtime(tmp_path: Path) -> None:
    note = tmp_path / "dir" / "stem-name.md"
    note.parent.mkdir()
    note.write_text("intro\n# Real Title\nbody\n")
    meta = note_meta(tmp_path, SearchHit("dir/stem-name.md", "h", "b", 1.0, "both"))
    assert meta.title == "Real Title"
    assert meta.modified == date.today().isoformat()


def test_note_meta_falls_back_to_stem_when_no_h1_or_missing(tmp_path: Path) -> None:
    (tmp_path / "plain.md").write_text("no heading here")
    assert (
        note_meta(tmp_path, SearchHit("plain.md", "h", "b", 1.0, "both")).title
        == "plain"
    )
    gone = note_meta(tmp_path, SearchHit("gone.md", "h", "b", 1.0, "both"))
    assert gone.title == "gone" and gone.modified == ""


def test_payload_carries_title_and_date_and_stays_bounded() -> None:
    hit = SearchHit("n.md", "H", "body", 1.0, "both")
    from chief_obsidian_memory.judge import NoteMeta

    payload = _payload("T", hit, NoteMeta("My Note", "2026-01-02"))
    assert "Title: My Note\nLast modified: 2026-01-02\n" in payload
    huge = _payload("T", hit, NoteMeta("t" * 5000, "2026-01-02"))
    assert len(huge) < 1500


def test_total_payload_stays_under_documented_bound() -> None:
    from chief_obsidian_memory.judge import NoteMeta

    s = MemorySettings()
    msgs = [{"role": "user", "content": "m" * 50_000} for _ in range(200)]
    header = turn_header("+1" + "9" * 500, "t", s)
    tr = format_transcript(msgs, "u" * 50_000, s, header)
    hit = SearchHit("p/" * 5000 + "n.md", "H" * 5000, "b" * 50_000, 1.0, "both")
    assert len(_payload(tr, hit, NoteMeta("t" * 5000, "2026-01-02"))) < 31_000
