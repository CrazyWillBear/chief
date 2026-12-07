"""Tiered recall, bounded gate payloads, and backup exclusion.

The gate is a real ``Classifier`` over the shipped definition with a TypeSafe
stub that answers a Noul score per candidate path, so the tiers are exercised
end to end without a model.
"""

from pathlib import Path
from typing import Any

import pytest
from chief_obsidian_memory import embedding
from chief_obsidian_memory.config import MemorySettings
from chief_obsidian_memory.judge import (
    _MAX_MESSAGES,
    _MESSAGE_CHARS,
    _excerpt,
    _payload,
    format_transcript,
    run_judge,
)
from chief_obsidian_memory.retrieval import SearchHit

from chief.classifiers import Classifier, ClassifierRegistry
from tests.fakes import FakeProvider, text_turn, typesafe_stub

SHIPPED = Path("packages/obsidian-memory/classifiers")


def _scored(scores: dict[str, float]) -> Classifier:
    """A real Classifier whose TypeSafe stub scores each candidate by path."""

    def reply(state: dict[str, Any], _questions: dict[str, Any]) -> dict[str, Any]:
        text = state["text"]
        value = next(v for path, v in scores.items() if path in text)
        return {"score": {"type": "noul", "noul": value}}

    client, _ = typesafe_stub(reply)
    return Classifier(
        FakeProvider([]), ClassifierRegistry(SHIPPED), "m", typesafe=client
    )


def _hit(path: str, text: str = "body text") -> SearchHit:
    return SearchHit(path, f"Heading {path}", text, 0.9, "sem")


async def test_tiers_inject_point_and_drop_in_search_order(tmp_path: Path) -> None:
    classifier = _scored({"a.md": 0.9, "b.md": 0.6, "c.md": 0.2, "d.md": 0.85})
    hits = [
        _hit("a.md", "alpha body"),
        _hit("b.md", "beta body"),
        _hit("c.md"),
        _hit("d.md", "delta body"),
    ]
    out = await run_judge(
        classifier, "t", hits, MemorySettings(), tmp_path, allow_bodies=True
    )
    assert out is not None
    assert "alpha body" in out and "delta body" in out
    assert out.index("a.md") < out.index("d.md")
    assert "beta body" not in out  # pointer tier never carries the body
    assert f"{tmp_path / 'b.md'} :: Heading b.md" in out
    assert "c.md" not in out


async def test_thresholds_are_configurable(tmp_path: Path) -> None:
    classifier = _scored({"a.md": 0.6})
    settings = MemorySettings(inject_threshold=0.5)
    out = await run_judge(
        classifier,
        "t",
        [_hit("a.md", "alpha body")],
        settings,
        tmp_path,
        allow_bodies=True,
    )
    assert out is not None and "alpha body" in out


async def test_nothing_above_pointer_threshold_returns_none(tmp_path: Path) -> None:
    classifier = _scored({"a.md": 0.49})
    assert (
        await run_judge(
            classifier,
            "t",
            [_hit("a.md")],
            MemorySettings(),
            tmp_path,
            allow_bodies=True,
        )
        is None
    )


async def test_injected_excerpt_is_capped_and_pointers_survive(tmp_path: Path) -> None:
    classifier = _scored({"big.md": 0.95, "small.md": 0.6})
    settings = MemorySettings(excerpt_tokens=10, injection_cap_tokens=200)
    hits = [_hit("big.md", "x" * 5000), _hit("small.md")]
    out = await run_judge(classifier, "t", hits, settings, tmp_path, allow_bodies=True)
    assert out is not None
    assert "x" * 41 not in out  # 10 tokens ~ 40 chars
    assert "small.md" in out
    assert len(out) <= 200 * 4 + 1


async def test_many_strong_hits_cannot_crowd_out_pointers(tmp_path: Path) -> None:
    scores = {f"s{i}.md": 0.95 for i in range(4)} | {"p.md": 0.6}
    classifier = _scored(scores)
    settings = MemorySettings(excerpt_tokens=400, injection_cap_tokens=300)
    hits = [_hit(f"s{i}.md", "y" * 3000) for i in range(4)] + [_hit("p.md")]
    out = await run_judge(classifier, "t", hits, settings, tmp_path, allow_bodies=True)
    assert out is not None and "p.md" in out


async def test_llm_fallback_scores_land_in_the_pointer_tier(tmp_path: Path) -> None:
    # The shipped definition declares RELEVANT as 0.7: a binary fallback verdict
    # is never strong enough to inject a body.
    classifier = Classifier(
        FakeProvider([text_turn("RELEVANT")]), ClassifierRegistry(SHIPPED), "m"
    )
    out = await run_judge(
        classifier,
        "t",
        [_hit("a.md", "alpha body")],
        MemorySettings(),
        tmp_path,
        allow_bodies=True,
    )
    assert out is not None and "alpha body" not in out and "a.md" in out


async def test_unresolved_classifier_drops_the_candidate(tmp_path: Path) -> None:
    classifier = Classifier(
        FakeProvider([text_turn("maybe?")] * 3), ClassifierRegistry(SHIPPED), "m"
    )
    assert (
        await run_judge(
            classifier,
            "t",
            [_hit("a.md")],
            MemorySettings(),
            tmp_path,
            allow_bodies=True,
        )
        is None
    )


def test_gate_payload_is_bounded() -> None:
    settings = MemorySettings()
    messages = [{"role": "user", "content": "m" * 50_000} for _ in range(40)]
    transcript = format_transcript(messages, "u" * 50_000, settings)
    hit = SearchHit("n.md", "H" * 5000, "b" * 50_000, 1.0, "sem")
    payload = _payload(transcript, hit)
    # Well under a few thousand tokens (~4 chars each).
    assert len(payload) < 10_000 * 4 // 4
    assert transcript.count("\n") == settings.window + 1


def test_transcript_caps_each_message() -> None:
    out = format_transcript(
        [{"role": "user", "content": "z" * 1000}], "hi", MemorySettings()
    )
    assert "z" * (_MESSAGE_CHARS + 1) not in out and "…" in out


@pytest.mark.parametrize("window", [0, -3, 500])
def test_window_never_unbounds_the_message_count(window: int) -> None:
    messages = [{"role": "user", "content": f"m{i}"} for i in range(200)]
    out = format_transcript(messages, "now", MemorySettings(window=window))
    assert out.count("\n") == _MAX_MESSAGES + 1


def test_payload_clips_the_note_path_and_pointer_headings() -> None:
    hit = SearchHit("p/" * 5000 + "n.md", "H" * 5000, "body", 1.0, "sem")
    assert len(_payload("t", hit)) < 1000


def test_settings_defaults_and_overrides() -> None:
    defaults = MemorySettings.from_config(None)
    assert (defaults.inject_threshold, defaults.pointer_threshold) == (0.8, 0.5)
    custom = MemorySettings.from_config({"inject_threshold": 0.9})
    assert custom.inject_threshold == 0.9


@pytest.fixture(autouse=True)
def _warm_model(embedder: Any) -> Any:
    embedding._MODEL_CACHE["minishlab/potion-base-8M"] = embedder
    yield
    embedding._MODEL_CACHE.clear()


async def test_ambient_wake_gets_pointers_never_bodies(tmp_path: Path) -> None:
    classifier = _scored({"a.md": 0.95, "b.md": 0.6})
    hits = [_hit("a.md", "alpha body"), _hit("b.md", "beta body")]
    out = await run_judge(
        classifier, "t", hits, MemorySettings(), tmp_path, allow_bodies=False
    )
    assert out is not None and "alpha body" not in out and "beta body" not in out
    assert str(tmp_path / "a.md") in out and str(tmp_path / "b.md") in out


OLD_STYLE = """---
name: memory-relevance
description: Old yes/no gate with no scores.
labels: [RELEVANT, IRRELEVANT]
---
Is the note relevant?
"""


async def test_definition_without_scores_never_injects_bodies(tmp_path: Path) -> None:
    defs = tmp_path / "defs"
    defs.mkdir()
    (defs / "memory-relevance.md").write_text(OLD_STYLE)
    client, _ = typesafe_stub(lambda s, q: {"score": {"type": "noul", "noul": 1.0}})
    classifier = Classifier(
        FakeProvider([]), ClassifierRegistry(defs), "m", typesafe=client
    )
    out = await run_judge(
        classifier,
        "t",
        [_hit("a.md", "alpha body")],
        MemorySettings(),
        tmp_path,
        allow_bodies=True,
    )
    assert out is not None and "alpha body" not in out and "a.md" in out


async def test_llm_fallback_on_an_old_definition_makes_a_pointer(
    tmp_path: Path,
) -> None:
    # Without ``scores`` the fallback maps the first label to 1.0, which must
    # still not become a body.
    defs = tmp_path / "defs"
    defs.mkdir()
    (defs / "memory-relevance.md").write_text(OLD_STYLE)
    classifier = Classifier(
        FakeProvider([text_turn("RELEVANT")]), ClassifierRegistry(defs), "m"
    )
    out = await run_judge(
        classifier,
        "t",
        [_hit("a.md", "alpha body")],
        MemorySettings(),
        tmp_path,
        allow_bodies=True,
    )
    assert out is not None and "alpha body" not in out and "a.md" in out


async def test_one_failing_candidate_does_not_lose_the_others(
    tmp_path: Path,
) -> None:
    def reply(state: dict[str, Any], _questions: dict[str, Any]) -> dict[str, Any]:
        if "bad.md" in state["text"]:
            raise RuntimeError("provider exploded")
        return {"score": {"type": "noul", "noul": 0.6}}

    client, _ = typesafe_stub(reply)
    classifier = Classifier(
        FakeProvider([]), ClassifierRegistry(SHIPPED), "m", typesafe=client
    )
    out = await run_judge(
        classifier,
        "t",
        [_hit("bad.md"), _hit("good.md")],
        MemorySettings(),
        tmp_path,
        allow_bodies=True,
    )
    assert out is not None and "good.md" in out and "bad.md" not in out


def test_excerpt_heading_is_clipped(tmp_path: Path) -> None:
    hit = SearchHit("n.md", "H" * 5000, "body", 1.0, "sem")
    assert len(_excerpt(hit, tmp_path, MemorySettings())) < 1000


@pytest.mark.parametrize("ambient_n", [0, -1])
def test_ambient_n_below_one_is_rejected(ambient_n: int) -> None:
    with pytest.raises(ValueError, match="ambient_n"):
        MemorySettings.from_config({"ambient_n": ambient_n})
