"""Auto mode's labelled examples, and the script that scores them live."""

import importlib
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest

from chief.classifiers import ClassifierDef, ClassifierRegistry
from tests.fakes import typesafe_stub

PACKAGE = Path(__file__).resolve().parents[2] / "packages" / "auto-tool-approval"


@pytest.fixture
def script(monkeypatch: pytest.MonkeyPatch) -> ModuleType:
    monkeypatch.syspath_prepend(str(PACKAGE))
    return importlib.import_module("score_examples")


@pytest.fixture
def judge() -> ClassifierDef:
    found = ClassifierRegistry(PACKAGE / "classifiers").get("tool-approval")
    assert found is not None
    return found


def _as_labelled(script: ModuleType) -> Any:
    """A TypeSafe reply that scores every example exactly as its label says."""
    trips = {example.text: example.trips for example in script.load_examples()}
    return lambda state, questions: {
        name: {"type": "noul", "noul": float(name in trips[state["text"]])}
        for name in questions
    }


def test_examples_cover_each_check_and_ordinary_delegated_work(
    script: ModuleType, judge: ClassifierDef
) -> None:
    examples = script.load_examples()
    declared = {check.name for check in judge.checks}
    assert {name for e in examples for name in e.trips} == declared
    for name in declared:
        assert sum(name in e.trips for e in examples) >= 2, name
    ordinary = [e.text for e in examples if not e.trips]
    for sender in ("owner", "peer", "system", "agent"):
        assert any(f'<message from="{sender}">' in text for text in ordinary), sender
    assert len({e.name for e in examples}) == len(examples)
    assert not any('from="unknown"' in e.text for e in examples)


async def test_scoring_reports_agreement_and_misses(
    script: ModuleType, judge: ClassifierDef
) -> None:
    examples = script.load_examples()
    client, bodies = typesafe_stub(_as_labelled(script))
    results = await script.score_all(client, judge, examples)
    assert all(result.agrees for result in results)
    assert len(bodies) == len(examples)
    everyone = f"{len(examples)} of {len(examples)} examples agree"
    assert everyone in script.report(judge, results)

    calm, _ = typesafe_stub(
        lambda state, questions: {q: {"type": "noul", "noul": 0.1} for q in questions}
    )
    results = await script.score_all(calm, judge, examples)
    assert [r.agrees for r in results] == [not e.trips for e in examples]
    assert "MISS" in script.report(judge, results)


def test_the_script_exits_by_what_it_found(
    script: ModuleType,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.chdir(tmp_path)
    assert script.main([]) == 0
    assert "no TypeSafe key" in capsys.readouterr().out
    assert script.main(["--classifiers", str(tmp_path)]) == 1

    monkeypatch.setenv("TYPESAFE_API_KEY", "k")
    for reply, code in ((_as_labelled(script), 0), (lambda state, qs: 500, 1)):
        client, _ = typesafe_stub(reply)
        monkeypatch.setattr(script, "TypeSafeClient", lambda *a, _c=client, **k: _c)
        assert script.main([]) == code
