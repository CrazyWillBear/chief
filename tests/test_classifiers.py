"""Classifiers: an internal categorical-label primitive over the provider seam.

Definitions are markdown files (frontmatter: name, description, labels,
optional model; body: the classification prompt). ``classify`` drains a model
turn to one declared label, tolerant of case/whitespace, retrying twice more
before raising ``ClassifierError``.
"""

from pathlib import Path
from typing import Any

import pytest

from chief.classifier_checks import Check, match_checks
from chief.classifiers import (
    Classifier,
    ClassifierDef,
    ClassifierError,
    ClassifierRegistry,
    _match_label,
    validate,
)
from tests.fakes import FakeProvider, text_turn, typesafe_stub

WAKE_JUDGE = """---
name: wake-judge
description: Yes/no judgment for a monitor instruction.
labels: [YES, NO]
---
Decide whether the instruction is satisfied by the event.
"""

WITH_MODEL = """---
name: fancy
description: Uses its own model.
labels: [A, B]
model: from/frontmatter
---
Pick a letter.
"""


def make_classifiers(tmp_path: Path, **files: str) -> ClassifierRegistry:
    root = tmp_path / "classifiers"
    root.mkdir()
    for name, text in files.items():
        (root / f"{name}.md").write_text(text)
    return ClassifierRegistry(root)


def test_registry_parses_frontmatter_and_labels(tmp_path: Path) -> None:
    registry = make_classifiers(tmp_path, **{"wake-judge": WAKE_JUDGE})
    definitions = registry.scan()
    assert [d.name for d in definitions] == ["wake-judge"]
    definition = registry.get("wake-judge")
    assert isinstance(definition, ClassifierDef)
    assert definition.labels == ("YES", "NO")
    assert definition.description == "Yes/no judgment for a monitor instruction."
    assert definition.prompt.startswith("Decide whether the instruction")
    assert definition.model is None
    assert registry.get("nope") is None


async def test_classify_returns_matched_label(tmp_path: Path) -> None:
    registry = make_classifiers(tmp_path, **{"wake-judge": WAKE_JUDGE})
    provider = FakeProvider([text_turn("YES")])
    classifier = Classifier(provider, registry, "default/model")
    assert await classifier.classify("wake-judge", "anything") == "YES"


async def test_classifier_default_can_follow_a_live_callable(tmp_path: Path) -> None:
    registry = make_classifiers(tmp_path, **{"wake-judge": WAKE_JUDGE})
    live = ["m"]
    provider = FakeProvider([text_turn("YES"), text_turn("YES")])
    classifier = Classifier(provider, registry, lambda: live[0])
    await classifier.classify("wake-judge", "first")
    live[0] = "n"
    await classifier.classify("wake-judge", "second")
    assert provider.models == ["m", "n"]


async def test_classify_is_case_and_whitespace_tolerant(tmp_path: Path) -> None:
    registry = make_classifiers(tmp_path, **{"wake-judge": WAKE_JUDGE})
    lower = Classifier(FakeProvider([text_turn("  yes \n")]), registry, "m")
    assert await lower.classify("wake-judge", "x") == "YES"
    prefixed = Classifier(FakeProvider([text_turn("YES, definitely")]), registry, "m")
    assert await prefixed.classify("wake-judge", "x") == "YES"


async def test_classify_retries_then_returns(tmp_path: Path) -> None:
    registry = make_classifiers(tmp_path, **{"wake-judge": WAKE_JUDGE})
    provider = FakeProvider([text_turn("maybe"), text_turn("nah"), text_turn("NO")])
    classifier = Classifier(provider, registry, "m")
    assert await classifier.classify("wake-judge", "x") == "NO"
    assert len(provider.models) == 3


async def test_classify_raises_after_three_bad_replies(tmp_path: Path) -> None:
    registry = make_classifiers(tmp_path, **{"wake-judge": WAKE_JUDGE})
    provider = FakeProvider([text_turn("x")] * 3)
    classifier = Classifier(provider, registry, "m")
    with pytest.raises(ClassifierError):
        await classifier.classify("wake-judge", "x")
    assert len(provider.models) == 3


async def test_unknown_classifier_name_raises(tmp_path: Path) -> None:
    registry = make_classifiers(tmp_path, **{"wake-judge": WAKE_JUDGE})
    classifier = Classifier(FakeProvider([]), registry, "m")
    with pytest.raises(ClassifierError):
        await classifier.classify("ghost", "x")


async def test_model_resolution_prefers_frontmatter(tmp_path: Path) -> None:
    registry = make_classifiers(tmp_path, fancy=WITH_MODEL)
    provider = FakeProvider([text_turn("A")])
    classifier = Classifier(provider, registry, "default/model")
    assert await classifier.classify("fancy", "x") == "A"
    assert provider.models[0] == "from/frontmatter"


async def test_model_resolution_falls_back_to_default(tmp_path: Path) -> None:
    registry = make_classifiers(tmp_path, **{"wake-judge": WAKE_JUDGE})
    provider = FakeProvider([text_turn("NO")])
    classifier = Classifier(provider, registry, "default/model")
    assert await classifier.classify("wake-judge", "x") == "NO"
    assert provider.models[0] == "default/model"


async def test_typesafe_choice_answers_without_a_model_call(tmp_path: Path) -> None:
    registry = make_classifiers(tmp_path, **{"wake-judge": WAKE_JUDGE})
    client, bodies = typesafe_stub(
        lambda state, qs: {"label": {"type": "choice", "choice": "YES"}}
    )
    provider = FakeProvider([])
    classifier = Classifier(provider, registry, "m", typesafe=client)
    assert await classifier.classify("wake-judge", "the text") == "YES"
    assert provider.models == []
    question = bodies[0]["questions"]["label"]
    assert question["type"] == "choice"
    assert set(question["criteria"]) == {"YES", "NO"}
    assert question["instructions"].startswith("Decide whether the instruction")
    assert bodies[0]["state"] == {"text": "the text"}


async def test_typesafe_failure_falls_back_to_model(tmp_path: Path) -> None:
    registry = make_classifiers(tmp_path, **{"wake-judge": WAKE_JUDGE})
    client, _ = typesafe_stub(lambda state, qs: 429)
    provider = FakeProvider([text_turn("NO")])
    classifier = Classifier(provider, registry, "m", typesafe=client)
    assert await classifier.classify("wake-judge", "x") == "NO"
    assert provider.models == ["m"]


async def test_typesafe_undeclared_label_falls_back(tmp_path: Path) -> None:
    registry = make_classifiers(tmp_path, **{"wake-judge": WAKE_JUDGE})
    client, _ = typesafe_stub(
        lambda state, qs: {"label": {"type": "choice", "choice": "MAYBE"}}
    )
    provider = FakeProvider([text_turn("YES")])
    classifier = Classifier(provider, registry, "m", typesafe=client)
    assert await classifier.classify("wake-judge", "x") == "YES"


async def test_typesafe_skipped_and_model_overridden(tmp_path: Path) -> None:
    registry = make_classifiers(tmp_path, fancy=WITH_MODEL)
    client, bodies = typesafe_stub(lambda state, qs: 500)
    provider = FakeProvider([text_turn("B")])
    classifier = Classifier(provider, registry, "m", typesafe=client)
    label = await classifier.classify("fancy", "x", model="haiku", typesafe=False)
    assert label == "B"
    assert bodies == []
    assert provider.models == ["haiku"]


def test_match_label_prefers_longest_prefix() -> None:
    labels = ("SPAM", "SPAM_URGENT")
    assert _match_label("SPAM_URGENT!", labels) == "SPAM_URGENT"
    assert _match_label("SPAM here", labels) == "SPAM"
    assert _match_label("SPAM", labels) == "SPAM"  # exact pass still first


def test_validate_flags_malformed_definitions(tmp_path: Path) -> None:
    root = tmp_path / "classifiers"
    root.mkdir()
    (root / "no-name.md").write_text("---\ndescription: d\nlabels: [A]\n---\nbody\n")
    (root / "no-desc.md").write_text("---\nname: x\nlabels: [A]\n---\nbody\n")
    (root / "no-body.md").write_text(
        "---\nname: x\ndescription: d\nlabels: [A]\n---\n\n"
    )
    (root / "no-labels.md").write_text("---\nname: x\ndescription: d\n---\nbody\n")
    problems = validate(root)
    assert any("name" in p for p in problems)
    assert any("description" in p for p in problems)
    assert any("body" in p for p in problems)
    assert any("labels" in p for p in problems)


def test_validate_passes_well_formed(tmp_path: Path) -> None:
    make_classifiers(tmp_path, **{"wake-judge": WAKE_JUDGE})
    assert validate(tmp_path / "classifiers") == []


def test_validate_flags_bad_label_shapes(tmp_path: Path) -> None:
    root = tmp_path / "classifiers"
    root.mkdir()
    (root / "scalar-bool.md").write_text(
        "---\nname: x\ndescription: d\nlabels: true\n---\nbody\n"
    )
    (root / "scalar-str.md").write_text(
        "---\nname: x\ndescription: d\nlabels: NOPE\n---\nbody\n"
    )
    (root / "empty-label.md").write_text(
        "---\nname: x\ndescription: d\nlabels: ['']\n---\nbody\n"
    )
    problems = validate(root)
    assert any("scalar-bool" in p and "labels" in p for p in problems)
    assert any("scalar-str" in p and "labels" in p for p in problems)
    assert any("empty-label" in p for p in problems)


def test_registry_skips_malformed_definitions(tmp_path: Path) -> None:
    registry = make_classifiers(
        tmp_path,
        **{
            "wake-judge": WAKE_JUDGE,
            "unclosed": "---\nname: broken\ndescription: d\nlabels: [A]\n",
            "scalar": "---\njust a string\n---\nbody\n",
        },
    )
    assert [d.name for d in registry.scan()] == ["wake-judge"]
    assert registry.get("broken") is None


def test_validate_flags_unclosed_and_non_mapping(tmp_path: Path) -> None:
    root = tmp_path / "classifiers"
    root.mkdir()
    (root / "unclosed.md").write_text("---\nname: x\n")
    (root / "scalar.md").write_text("---\njust a string\n---\nbody\n")
    problems = validate(root)
    assert any("unclosed" in p and "closing" in p for p in problems)
    assert any("scalar" in p and "mapping" in p for p in problems)


WITH_SCORES = """---
name: graded
description: Declares its own label scores.
labels: [HIGH, MID, LOW]
scores: {HIGH: 0.9, MID: 0.5}
---
How strong is it?
"""


def _noul(value: float) -> dict[str, object]:
    return {"score": {"type": "noul", "noul": value}}


async def test_score_asks_typesafe_a_noul_question(tmp_path: Path) -> None:
    registry = make_classifiers(tmp_path, **{"wake-judge": WAKE_JUDGE})
    client, bodies = typesafe_stub(lambda state, qs: _noul(0.62))
    provider = FakeProvider([])
    classifier = Classifier(provider, registry, "m", typesafe=client)
    assert await classifier.score("wake-judge", "the text") == 0.62
    assert provider.models == []
    question = bodies[0]["questions"]["score"]
    assert question["type"] == "noul"
    assert question["instructions"].startswith("Decide whether the instruction")
    assert bodies[0]["state"] == {"text": "the text"}


async def test_score_falls_back_to_first_label_is_one(tmp_path: Path) -> None:
    registry = make_classifiers(tmp_path, **{"wake-judge": WAKE_JUDGE})
    client, _ = typesafe_stub(lambda state, qs: 400)
    first = Classifier(FakeProvider([text_turn("YES")]), registry, "m", typesafe=client)
    other = Classifier(FakeProvider([text_turn("NO")]), registry, "m", typesafe=client)
    assert await first.score("wake-judge", "x") == 1.0
    assert await other.score("wake-judge", "x") == 0.0


async def test_score_without_typesafe_uses_the_model(tmp_path: Path) -> None:
    registry = make_classifiers(tmp_path, **{"wake-judge": WAKE_JUDGE})
    client, bodies = typesafe_stub(lambda state, qs: _noul(0.1))
    provider = FakeProvider([text_turn("YES")])
    classifier = Classifier(provider, registry, "m", typesafe=client)
    assert await classifier.score("wake-judge", "x", typesafe=False) == 1.0
    assert bodies == []


async def test_score_non_noul_answer_falls_back(tmp_path: Path) -> None:
    registry = make_classifiers(tmp_path, **{"wake-judge": WAKE_JUDGE})
    client, _ = typesafe_stub(
        lambda state, qs: {"score": {"type": "choice", "choice": "YES"}}
    )
    classifier = Classifier(
        FakeProvider([text_turn("NO")]), registry, "m", typesafe=client
    )
    assert await classifier.score("wake-judge", "x") == 0.0


async def test_score_honors_declared_label_scores(tmp_path: Path) -> None:
    registry = make_classifiers(tmp_path, graded=WITH_SCORES)
    replies = [text_turn("HIGH"), text_turn("MID"), text_turn("LOW")]
    classifier = Classifier(FakeProvider(replies), registry, "m")
    got = [await classifier.score("graded", "x") for _ in range(3)]
    assert got == [0.9, 0.5, 0.0]


async def test_score_raises_like_classify(tmp_path: Path) -> None:
    registry = make_classifiers(tmp_path, **{"wake-judge": WAKE_JUDGE})
    bad = Classifier(FakeProvider([text_turn("?")] * 3), registry, "m")
    with pytest.raises(ClassifierError):
        await bad.score("wake-judge", "x")
    with pytest.raises(ClassifierError):
        await bad.score("missing", "x")


def test_validate_flags_bad_scores(tmp_path: Path) -> None:
    root = tmp_path / "classifiers"
    root.mkdir()
    (root / "ghost.md").write_text(
        "---\nname: a\ndescription: d\nlabels: [A]\nscores: {Z: 0.5}\n---\nb\n"
    )
    (root / "range.md").write_text(
        "---\nname: b\ndescription: d\nlabels: [A]\nscores: {A: 2}\n---\nb\n"
    )
    problems = validate(root)
    assert any("ghost" in p and "scores" in p for p in problems)
    assert any("range" in p and "scores" in p for p in problems)


@pytest.mark.parametrize(
    "scores", ["[1, 2]", "{HIGH: high}", "{HIGH: 2}", "{HIGH: true}", "5", "{1: 0.5}"]
)
def test_malformed_scores_never_break_scanning(tmp_path: Path, scores: str) -> None:
    text = WITH_SCORES.replace("{HIGH: 0.9, MID: 0.5}", scores)
    registry = make_classifiers(tmp_path, graded=text)
    found = registry.get("graded")
    assert found is not None and "HIGH" not in found.scores


def test_malformed_score_entry_is_skipped_but_good_ones_kept(tmp_path: Path) -> None:
    text = WITH_SCORES.replace("{HIGH: 0.9, MID: 0.5}", "{HIGH: 0.9, MID: nope}")
    found = make_classifiers(tmp_path, graded=text).get("graded")
    assert found is not None and found.scores == {"HIGH": 0.9}


def test_scores_for_undeclared_labels_are_dropped(tmp_path: Path) -> None:
    text = WITH_SCORES.replace("{HIGH: 0.9, MID: 0.5}", "{HIGH: 0.9, GHOST: 0.7}")
    found = make_classifiers(tmp_path, graded=text).get("graded")
    assert found is not None and found.scores == {"HIGH": 0.9}


async def test_score_missing_answer_key_falls_back(tmp_path: Path) -> None:
    from chief.typesafe import Answer

    class Silent:
        async def ask(self, *_a: object, **_k: object) -> dict[str, Answer]:
            return {}

    registry = make_classifiers(tmp_path, **{"wake-judge": WAKE_JUDGE})
    classifier = Classifier(
        FakeProvider([text_turn("YES")]), registry, "m", typesafe=Silent()
    )
    assert await classifier.score("wake-judge", "x") == 1.0


def test_score_of_without_labels_is_zero() -> None:
    empty = ClassifierDef("e", "d", (), "p", None)
    assert empty.score_of("X") == 0.0


RISKS = """---
name: risks
description: Two checks.
checks:
  - {name: leak, question: "Does it leak?", threshold: 0.85, reason: leaks data}
  - {name: spend, question: "Does it spend?", threshold: 0.5, reason: spends money}
---
The shared guide.
"""


def _scores(**scores: float) -> Any:
    return lambda state, qs: {
        name: {"type": "noul", "noul": scores[name]} for name in qs
    }


def _names(tripped: tuple[Check, ...]) -> list[str]:
    return [check.name for check in tripped]


def test_checks_are_parsed_in_file_order(tmp_path: Path) -> None:
    found = make_classifiers(tmp_path, risks=RISKS).get("risks")
    assert found is not None
    assert found.checks == (
        Check("leak", "Does it leak?", 0.85, "leaks data"),
        Check("spend", "Does it spend?", 0.5, "spends money"),
    )
    assert validate(tmp_path / "classifiers") == []


@pytest.mark.parametrize(
    ("old", "new"),
    [
        ("threshold: 0.85", "threshold: 1.5"),
        ("threshold: 0.85", "threshold: high"),
        ("threshold: 0.85", "threshold: true"),
        ("threshold: 0.85", "threshold: .nan"),
        (", threshold: 0.85", ""),
        ("name: leak", "name: spend"),
        ("name: leak", "name: none"),
        ("name: leak", "name: two words"),
        ("name: leak", "name: 5"),
        ("reason: leaks data", "reason: ''"),
        ('question: "Does it leak?"', "question: 5"),
        ("reason: leaks data", "reason: leaks data, extra: 1"),
        ("{name: leak", "[{name: leak"),
    ],
)
async def test_one_bad_check_voids_them_all_and_fails_the_check(
    tmp_path: Path, old: str, new: str
) -> None:
    text = RISKS.replace(old, new)
    assert text != RISKS
    registry = make_classifiers(tmp_path, risks=text)
    problems = validate(tmp_path / "classifiers")
    found = registry.get("risks")
    # The unclosed list is no yaml at all: the whole file is unreadable.
    assert problems and (found is None or found.checks == ())
    client, bodies = typesafe_stub(_scores(leak=0, spend=0))
    classifier = Classifier(FakeProvider([]), registry, "m", typesafe=client)
    with pytest.raises(ClassifierError):
        await classifier.check("risks", "x")
    assert bodies == []


@pytest.mark.parametrize("checks", ["[]", "{}", "leak", "[leak]"])
def test_validate_flags_checks_that_are_no_list_of_mappings(
    tmp_path: Path, checks: str
) -> None:
    text = f"---\nname: x\ndescription: d\nchecks: {checks}\n---\nbody\n"
    registry = make_classifiers(tmp_path, x=text)
    assert any("checks" in p for p in validate(tmp_path / "classifiers"))
    found = registry.get("x")
    assert found is not None and found.checks == ()


@pytest.mark.parametrize(
    ("scores", "tripped"),
    [
        ({"leak": 0.84, "spend": 0.49}, []),
        ({"leak": 0.85, "spend": 0.49}, ["leak"]),
        ({"leak": 0.84, "spend": 0.5}, ["spend"]),
        ({"leak": 1.0, "spend": 1.0}, ["leak", "spend"]),
    ],
)
async def test_check_asks_every_question_in_one_request(
    tmp_path: Path, scores: dict[str, float], tripped: list[str]
) -> None:
    registry = make_classifiers(tmp_path, risks=RISKS)
    client, bodies = typesafe_stub(_scores(**scores))
    provider = FakeProvider([])
    classifier = Classifier(provider, registry, "m", typesafe=client)
    checked = await classifier.check("risks", "the call")
    assert _names(checked.tripped) == tripped
    assert checked.scores == scores
    assert [c.name for c in checked.checks] == ["leak", "spend"]
    [body] = bodies
    assert body["state"] == {"text": "the call"}
    assert body["questions"] == {
        name: {"type": "noul", "instructions": f"The shared guide.\n\n{question}"}
        for name, question in (("leak", "Does it leak?"), ("spend", "Does it spend?"))
    }
    assert provider.models == []


@pytest.mark.parametrize(
    "answers", [500, {"leak": {"type": "noul", "noul": 1}}, {"leak": {}, "spend": {}}]
)
async def test_check_falls_back_to_one_model_turn(tmp_path: Path, answers: Any) -> None:
    registry = make_classifiers(tmp_path, risks=RISKS)
    client, _ = typesafe_stub(lambda state, qs: answers)
    provider = FakeProvider([text_turn("spend"), text_turn("NONE")])
    classifier = Classifier(provider, registry, "m", typesafe=client)
    checked = await classifier.check("risks", "x", model="judge")
    assert _names(checked.tripped) == ["spend"]
    checked = await classifier.check("risks", "x")
    assert checked.tripped == () and checked.scores is None
    assert provider.models == ["judge", "m"]
    system = provider.calls[0][0]["content"]
    assert "The shared guide." in system and "leak: Does it leak?" in system


async def test_check_gives_up_after_three_unparseable_replies(tmp_path: Path) -> None:
    registry = make_classifiers(tmp_path, risks=RISKS)
    provider = FakeProvider([text_turn(r) for r in ("ALLOW", "", "leak or not")])
    with pytest.raises(ClassifierError):
        await Classifier(provider, registry, "m").check("risks", "x")
    assert len(provider.calls) == 3


async def test_check_needs_a_definition_that_declares_checks(tmp_path: Path) -> None:
    registry = make_classifiers(tmp_path, **{"wake-judge": WAKE_JUDGE})
    classifier = Classifier(FakeProvider([]), registry, "m")
    for name in ("wake-judge", "ghost"):
        with pytest.raises(ClassifierError):
            await classifier.check(name, "x")


@pytest.mark.parametrize(
    ("reply", "expected"),
    [
        ("NONE", []),
        (" none. ", []),
        ("leak", ["leak"]),
        ("Spend, LEAK.", ["leak", "spend"]),
        ("leak\nspend", ["leak", "spend"]),
        ("NONE, leak", None),
        ("leak and spend", None),
        ("leaks", None),
        ("", None),
        (",", None),
    ],
)
def test_match_checks_reads_only_an_exact_list_of_names(
    reply: str, expected: list[str] | None
) -> None:
    checks = (Check("leak", "q", 0.8, "r"), Check("spend", "q", 0.8, "r"))
    found = match_checks(reply, checks)
    assert (None if found is None else _names(found)) == expected
