"""Classifiers: an internal categorical-label primitive over the provider seam.

Definitions are markdown files (frontmatter: name, description, labels,
optional model; body: the classification prompt). ``classify`` drains a model
turn to one declared label, tolerant of case/whitespace, retrying twice more
before raising ``ClassifierError``.
"""

import asyncio
import json
from collections.abc import Collection
from pathlib import Path
from typing import Any

import pytest

from chief.audit import AuditLog
from chief.classifier_checks import Check, match_checks
from chief.classifier_defs import parse_definition
from chief.classifier_models import ClassifierModels
from chief.classifiers import (
    Classifier,
    ClassifierDef,
    ClassifierError,
    ClassifierRegistry,
    _match_label,
    validate,
)
from chief.config import ClassifierSettings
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


MINE = WAKE_JUDGE.replace("Yes/no judgment for a monitor instruction.", "My own judge.")


def make_classifiers(
    tmp_path: Path, *, shipped: Collection[str] = (), **files: str
) -> ClassifierRegistry:
    root = tmp_path / "classifiers"
    root.mkdir()
    for name, text in files.items():
        (root / f"{name}.md").write_text(text)
    return ClassifierRegistry(root, lambda: shipped)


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


@pytest.mark.parametrize(
    ("replies", "label"),
    [
        (["YES"], "YES"),
        (["  yes \n"], "YES"),
        (["YES, definitely"], "YES"),
        (["maybe", "nah", "NO"], "NO"),  # the third and last try
    ],
)
async def test_classify_reads_a_label_from_messy_replies(
    tmp_path: Path, replies: list[str], label: str
) -> None:
    registry = make_classifiers(tmp_path, **{"wake-judge": WAKE_JUDGE})
    provider = FakeProvider([text_turn(reply) for reply in replies])
    classifier = Classifier(provider, registry, "m")
    assert await classifier.classify("wake-judge", "x") == label
    assert provider.models == ["m"] * len(replies)


async def test_classifier_default_can_follow_a_live_callable(tmp_path: Path) -> None:
    registry = make_classifiers(tmp_path, **{"wake-judge": WAKE_JUDGE})
    live = ["m"]
    provider = FakeProvider([text_turn("YES"), text_turn("YES")])
    classifier = Classifier(provider, registry, lambda: live[0])
    await classifier.classify("wake-judge", "first")
    live[0] = "n"
    await classifier.classify("wake-judge", "second")
    assert provider.models == ["m", "n"]


async def test_model_resolution_prefers_frontmatter(tmp_path: Path) -> None:
    registry = make_classifiers(tmp_path, fancy=WITH_MODEL)
    provider = FakeProvider([text_turn("A")])
    classifier = Classifier(provider, registry, "default/model")
    assert await classifier.classify("fancy", "x") == "A"
    assert provider.models[0] == "from/frontmatter"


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


@pytest.mark.parametrize(
    "answer", [429, {"label": {"type": "choice", "choice": "MAYBE"}}]
)
async def test_an_unusable_typesafe_answer_falls_back_to_the_model(
    tmp_path: Path, answer: Any
) -> None:
    registry = make_classifiers(tmp_path, **{"wake-judge": WAKE_JUDGE})
    client, _ = typesafe_stub(lambda state, qs: answer)
    provider = FakeProvider([text_turn("NO")])
    classifier = Classifier(provider, registry, "m", typesafe=client)
    assert await classifier.classify("wake-judge", "x") == "NO"
    assert provider.models == ["m"]


async def test_typesafe_skipped_and_the_calls_backup_used(tmp_path: Path) -> None:
    registry = make_classifiers(tmp_path, **{"wake-judge": WAKE_JUDGE})
    client, bodies = typesafe_stub(lambda state, qs: 500)
    provider = FakeProvider([text_turn("NO")])
    classifier = Classifier(provider, registry, "m", typesafe=client)
    label = await classifier.classify("wake-judge", "x", model="haiku", typesafe=False)
    assert label == "NO"
    assert bodies == []
    assert provider.models == ["haiku"]


JEV_ANSWERS = {
    "label": {"type": "choice", "choice": "YES"},
    "score": {"type": "noul", "noul": 1.0},
    "leak": {"type": "noul", "noul": 1.0},
    "spend": {"type": "noul", "noul": 0.0},
}


def jev(up: bool = True) -> tuple[Any, list[dict[str, Any]]]:
    return typesafe_stub(
        lambda state, qs: {n: JEV_ANSWERS[n] for n in qs} if up else 500
    )


def audited(path: Path) -> list[tuple[str, str | None, bool]]:
    rows = [json.loads(line) for line in path.read_text().splitlines()]
    assert {row["kind"] for row in rows} == {"classifier"}
    return [(row["classifier"], row["model"], row["backup"]) for row in rows]


@pytest.mark.parametrize("configured", [None, "from/config"])
async def test_the_model_named_for_a_classifier_answers_it_instead_of_jev(
    tmp_path: Path, configured: str | None
) -> None:
    registry = make_classifiers(tmp_path, fancy=WITH_MODEL)
    client, bodies = jev()
    provider = FakeProvider([text_turn("A")])
    own = {"fancy": ClassifierSettings(model=configured)} if configured else {}
    models = ClassifierModels({"classifier": "jev"}, own)
    classifier = Classifier(provider, registry, "m", typesafe=client, models=models)
    assert await classifier.classify("fancy", "x") == "A"
    assert provider.models == [configured or "from/frontmatter"]
    assert bodies == []


def test_a_removed_model_named_for_one_classifier_is_left_out(tmp_path: Path) -> None:
    registry = make_classifiers(tmp_path, fancy=WITH_MODEL)
    models = ClassifierModels({}, {"fancy": ClassifierSettings(model="gone")})
    classifier = Classifier(
        FakeProvider([]),
        registry,
        "m",
        models=models,
        own_model=lambda model: None if model == "gone" else model,
    )
    definition = registry.get("fancy")
    assert definition is not None
    assert classifier.order(definition) == ("m",)
    # So is one a preview of a save would name.
    assert classifier.order(definition, models=models) == ("m",)


@pytest.mark.parametrize("stalls", [False, True])
async def test_jev_steps_in_as_the_backup_of_every_method(
    tmp_path: Path, stalls: bool
) -> None:
    registry = make_classifiers(tmp_path, risks=RISKS, **{"wake-judge": WAKE_JUDGE})
    client, bodies = jev()
    provider = FakeProvider([RuntimeError("down")] * 3)
    if stalls:
        provider.gate = asyncio.Event()
    roles = {"classifier": "haiku", "classifier_backup": "jev"}
    classifier = Classifier(
        provider,
        registry,
        "m",
        typesafe=client,
        models=ClassifierModels(roles),
        audit=AuditLog(tmp_path / "audit.jsonl"),
        timeout_s=0.01,
    )
    assert await classifier.classify("wake-judge", "x") == "YES"
    assert await classifier.score("wake-judge", "x") == 1.0
    assert _names((await classifier.check("risks", "x")).tripped) == ["leak"]
    assert provider.models == ["haiku"] * 3 and len(bodies) == 3
    assert audited(tmp_path / "audit.jsonl") == [
        ("wake-judge", "jev", True),
        ("wake-judge", "jev", True),
        ("risks", "jev", True),
    ]


async def test_the_last_model_is_not_cut_off(tmp_path: Path) -> None:
    registry = make_classifiers(tmp_path, **{"wake-judge": WAKE_JUDGE})
    provider = FakeProvider([text_turn("YES")])
    provider.gate = asyncio.Event()
    asyncio.get_running_loop().call_later(0.05, provider.gate.set)
    classifier = Classifier(provider, registry, "m", timeout_s=0.001)
    assert await classifier.classify("wake-judge", "x") == "YES"


@pytest.mark.parametrize(
    ("roles", "key", "up", "row"),
    [
        ({}, True, True, ("wake-judge", "jev", False)),
        ({}, True, False, ("wake-judge", "m", True)),
        ({}, False, True, ("wake-judge", "m", False)),
        ({"classifier": "jev"}, False, True, ("wake-judge", "m", True)),
        ({"classifier": "haiku"}, True, True, ("wake-judge", "haiku", False)),
        (
            {"classifier": "jev", "classifier_backup": "jev"},
            False,
            True,
            ("wake-judge", None, False),
        ),
    ],
)
async def test_the_audit_says_who_answered_and_never_the_text(
    tmp_path: Path,
    roles: dict[str, str],
    key: bool,
    up: bool,
    row: tuple[str, str | None, bool],
) -> None:
    registry = make_classifiers(tmp_path, **{"wake-judge": WAKE_JUDGE})
    log = tmp_path / "audit.jsonl"
    classifier = Classifier(
        FakeProvider([text_turn("YES")]),
        registry,
        "m",
        typesafe=jev(up)[0] if key else None,
        models=ClassifierModels(roles),
        audit=AuditLog(log),
    )
    if row[1] is None:
        with pytest.raises(ClassifierError):
            await classifier.classify("wake-judge", "PRIVATE")
    else:
        assert await classifier.classify("wake-judge", "PRIVATE") == "YES"
    assert audited(log) == [row]
    assert "PRIVATE" not in log.read_text()


async def test_a_cancelled_run_is_audited_and_a_broken_audit_changes_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    registry = make_classifiers(tmp_path, **{"wake-judge": WAKE_JUDGE})
    provider = FakeProvider([text_turn("YES")])
    provider.gate = asyncio.Event()
    audit = AuditLog(tmp_path / "audit.jsonl")
    classifier = Classifier(provider, registry, "m", audit=audit)
    with pytest.raises(TimeoutError):
        await asyncio.wait_for(classifier.classify("wake-judge", "x"), 0.01)
    assert audited(tmp_path / "audit.jsonl") == [("wake-judge", None, False)]

    def full(kind: str, **data: object) -> None:
        raise OSError("disk full")

    monkeypatch.setattr(audit, "record", full)
    provider.gate.set()
    assert await classifier.classify("wake-judge", "x") == "YES"


def test_match_label_prefers_longest_prefix() -> None:
    labels = ("SPAM", "SPAM_URGENT")
    assert _match_label("SPAM_URGENT!", labels) == "SPAM_URGENT"
    assert _match_label("SPAM here", labels) == "SPAM"
    assert _match_label("SPAM", labels) == "SPAM"  # exact pass still first


@pytest.mark.parametrize(
    ("text", "problem"),
    [
        ("---\nname: x\n", "closing"),
        ("---\njust a string\n---\nbody\n", "mapping"),
        (WAKE_JUDGE.replace("name: wake-judge\n", ""), "'name'"),
        (WAKE_JUDGE.replace("description:", "about:"), "'description'"),
        (WAKE_JUDGE.partition("Decide")[0], "body"),
        (WAKE_JUDGE.replace("labels: [YES, NO]\n", ""), "'labels' must be"),
        (WAKE_JUDGE.replace("[YES, NO]", "true"), "'labels' must be"),
        (WAKE_JUDGE.replace("[YES, NO]", "NOPE"), "'labels' must be"),
        (WAKE_JUDGE.replace("[YES, NO]", "['']"), "every label"),
        (WAKE_JUDGE.replace("NO]", "NO]\nscores: [1]"), "'scores' must be"),
        (WAKE_JUDGE.replace("NO]", "NO]\nscores: {Z: 1}"), "scores key 'Z'"),
        (WAKE_JUDGE.replace("NO]", "NO]\nscores: {NO: 2}"), "scores value for 'NO'"),
        (WAKE_JUDGE.replace("NO]", "NO]\nscores: {NO: true}"), "scores value for"),
        (WAKE_JUDGE.replace("NO]", "NO]\ncounts_as_yes: MAYBE"), "counts_as_yes"),
    ],
)
def test_validate_names_each_problem(tmp_path: Path, text: str, problem: str) -> None:
    make_classifiers(tmp_path, x=text)
    (found,) = validate(tmp_path / "classifiers")
    path = tmp_path / "classifiers" / "x.md"
    assert problem in found.removeprefix(f"{path}: ")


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


@pytest.mark.parametrize(
    "bad",
    [
        b"---\nname: x\ndescription: d\nlabels: true\n---\nb\n",
        b"---\nname: x\ndescription: d\nlabels: A\n---\nb\n",
        b"---\nname: x\ndescription: 2026-13-01\nlabels: [A]\n---\nb\n",
        b"---\nname: x\ndescription: d\nlabels: [!!bool maybe]\n---\nb\n",
        b"---\nname: x\ndescription: !!timestamp x\nlabels: [A]\n---\nb\n",
        b"---\n" + b"[" * 3000 + b"\n---\nb\n",
        b"\xff\xfe\x80",
        b"no frontmatter",
        None,  # a directory named like a definition
    ],
    ids=[
        "labels-true",
        "labels-string",
        "bad-date",
        "bool-maybe",
        "timestamp-x",
        "deep-nesting",
        "not-utf8",
        "no-head",
        "dir",
    ],
)
def test_one_bad_file_is_skipped_with_a_warning(
    tmp_path: Path, caplog: pytest.LogCaptureFixture, bad: bytes | None
) -> None:
    registry = make_classifiers(
        tmp_path, **{"wake-judge": WAKE_JUDGE, "README": "about\n"}
    )
    bad_file = tmp_path / "classifiers" / "a-bad.md"
    if bad is None:
        bad_file.mkdir()
    else:
        bad_file.write_bytes(bad)
    assert [d.name for d in registry.scan()] == ["wake-judge"]
    assert str(bad_file) in caplog.text
    assert "README.md" not in caplog.text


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
    with pytest.raises(ClassifierError):
        await bad.classify("missing", "x")


@pytest.mark.parametrize(
    "scores", ["[1, 2]", "{HIGH: high}", "{HIGH: 2}", "{HIGH: true}", "5", "{1: 0.5}"]
)
def test_malformed_scores_never_break_scanning(tmp_path: Path, scores: str) -> None:
    text = WITH_SCORES.replace("{HIGH: 0.9, MID: 0.5}", scores)
    registry = make_classifiers(tmp_path, graded=text)
    found = registry.get("graded")
    assert found is not None and "HIGH" not in found.scores


@pytest.mark.parametrize("bad", ["MID: nope", "GHOST: 0.7"])
def test_only_bad_scores_are_dropped(tmp_path: Path, bad: str) -> None:
    text = WITH_SCORES.replace("MID: 0.5", bad)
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


def test_no_shipped_classifier_names_a_model() -> None:
    # Its ``model:`` would beat the owner's ``models.classifier``.
    repo = Path(__file__).resolve().parents[1]
    roots = [repo / "core-classifiers", *repo.glob("packages/*/classifiers")]
    shipped = [d for root in roots for d in ClassifierRegistry(root).scan()]
    assert len(shipped) >= 4
    assert [d.name for d in shipped if d.model is not None] == []


def test_every_shipped_classifier_is_named_by_its_file() -> None:
    # An owner's file is told apart from a shipped one by name, so they must agree.
    repo = Path(__file__).resolve().parents[1]
    files = [
        *(repo / "core-classifiers").glob("*.md"),
        *repo.glob("packages/*/classifiers/*.md"),
    ]
    files = [path for path in files if path.name != "README.md"]
    assert len(files) >= 4
    for path in files:
        definition = parse_definition(path, path.read_text())
        assert definition is not None and definition.name == path.stem, path


@pytest.mark.parametrize("owner", ["a-mine", "z-mine"])
def test_a_shipped_name_beats_an_owner_file_whichever_sorts_first(
    tmp_path: Path, owner: str
) -> None:
    registry = make_classifiers(
        tmp_path,
        shipped={"wake-judge.md"},
        **{"wake-judge": WAKE_JUDGE, owner: MINE},
    )
    definition = registry.get("wake-judge")
    assert definition is not None
    assert definition.description == "Yes/no judgment for a monitor instruction."
    assert registry.unused() == {f"{owner}.md": ("wake-judge", "wake-judge.md")}


def test_of_two_owner_files_with_one_name_the_first_by_file_name_stays(
    tmp_path: Path,
) -> None:
    registry = make_classifiers(tmp_path, **{"b-mine": WAKE_JUDGE, "a-mine": MINE})
    definition = registry.get("wake-judge")
    assert definition is not None and definition.description == "My own judge."
    assert [d.name for d in registry.scan()] == ["wake-judge"]
    assert registry.unused() == {"b-mine.md": ("wake-judge", "a-mine.md")}


def test_a_shipped_copy_that_does_not_parse_still_holds_its_name(
    tmp_path: Path,
) -> None:
    registry = make_classifiers(
        tmp_path,
        shipped={"wake-judge.md"},
        **{"wake-judge": "no frontmatter\n", "a-mine": MINE},
    )
    assert registry.get("wake-judge") is None
    assert registry.unused() == {"a-mine.md": ("wake-judge", "wake-judge.md")}


def test_a_missing_shipped_file_still_holds_its_name(tmp_path: Path) -> None:
    registry = make_classifiers(
        tmp_path, shipped={"wake-judge.md"}, **{"a-mine": WAKE_JUDGE}
    )
    assert registry.get("wake-judge") is None
    assert registry.unused() == {"a-mine.md": ("wake-judge", "wake-judge.md")}


def test_a_shipped_file_renamed_to_another_shipped_name_does_not_take_it(
    tmp_path: Path,
) -> None:
    renamed = WAKE_JUDGE.replace(
        "Yes/no judgment for a monitor instruction.", "Renamed."
    )
    registry = make_classifiers(
        tmp_path,
        shipped={"wake-judge.md", "tool-approval.md"},
        **{"wake-judge": WAKE_JUDGE, "tool-approval": renamed},
    )
    definition = registry.get("wake-judge")
    assert definition is not None
    assert definition.description == "Yes/no judgment for a monitor instruction."
    assert registry.unused() == {"tool-approval.md": ("wake-judge", "wake-judge.md")}


@pytest.mark.parametrize(
    ("thresholds", "tripped"),
    [
        ({}, ["spend"]),
        ({"leak": 0.7}, ["leak", "spend"]),
        ({"spend": 0.9}, []),
        ({"unknown": 0.1}, ["spend"]),  # a name no check declares is ignored
    ],
)
async def test_a_threshold_set_for_a_classifier_decides_its_checks(
    tmp_path: Path, thresholds: dict[str, float], tripped: list[str]
) -> None:
    registry = make_classifiers(tmp_path, risks=RISKS)
    client, _ = typesafe_stub(_scores(leak=0.8, spend=0.6))
    own = {"risks": ClassifierSettings(thresholds=thresholds)}
    models = ClassifierModels(own=own)
    classifier = Classifier(
        FakeProvider([]), registry, "m", typesafe=client, models=models
    )
    checked = await classifier.check("risks", "x")
    assert _names(checked.tripped) == tripped
    assert checked.scores == {"leak": 0.8, "spend": 0.6}
    assert [c.threshold for c in checked.checks] == [
        thresholds.get("leak", 0.85),
        thresholds.get("spend", 0.5),
    ]


async def test_new_models_reach_the_next_call(tmp_path: Path) -> None:
    registry = make_classifiers(tmp_path, **{"wake-judge": WAKE_JUDGE})
    provider = FakeProvider([text_turn("YES"), text_turn("NO")])
    classifier = Classifier(
        provider, registry, "m", models=ClassifierModels({"classifier": "a"})
    )
    assert await classifier.classify("wake-judge", "x") == "YES"
    classifier.set_models(ClassifierModels({"classifier": "b"}))
    assert classifier.models == ClassifierModels({"classifier": "b"})
    assert await classifier.classify("wake-judge", "x") == "NO"
    assert provider.models == ["a", "b"]


async def test_new_thresholds_reach_the_next_check(tmp_path: Path) -> None:
    registry = make_classifiers(tmp_path, risks=RISKS)
    client, _ = typesafe_stub(_scores(leak=0.8, spend=0.6))
    classifier = Classifier(FakeProvider([]), registry, "m", typesafe=client)
    assert _names((await classifier.check("risks", "x")).tripped) == ["spend"]
    own = {"risks": ClassifierSettings(thresholds={"leak": 0.7})}
    classifier.set_models(ClassifierModels(own=own))
    assert classifier.settings("risks") == own["risks"]
    assert _names((await classifier.check("risks", "x")).tripped) == ["leak", "spend"]


@pytest.mark.parametrize(
    ("yes", "counts"),
    [("YES", "YES"), ("MAYBE", None), ("", None), ("[YES]", None)],
)
def test_counts_as_yes_is_a_declared_label_or_nothing(
    tmp_path: Path, yes: str, counts: str | None
) -> None:
    text = WAKE_JUDGE.replace("NO]", f"NO]\ncounts_as_yes: {yes}")
    registry = make_classifiers(tmp_path, **{"wake-judge": text})
    definition = registry.get("wake-judge")
    assert definition is not None and definition.counts_as_yes == counts


def test_order_under_models_not_yet_saved_is_what_they_would_give(
    tmp_path: Path,
) -> None:
    classifier = Classifier(
        FakeProvider([]),
        ClassifierRegistry(tmp_path),
        "live",
        models=ClassifierModels({"classifier": "a", "classifier_backup": "z"}),
    )
    definition = ClassifierDef("wake-judge", "d", ("YES",), "p", None)
    unsaved = ClassifierModels({"classifier": "b", "classifier_backup": "z"})

    assert classifier.order(definition) == ("a", "z")
    assert classifier.order(definition, models=unsaved) == ("b", "z")
    assert classifier.order(definition) == ("a", "z")
