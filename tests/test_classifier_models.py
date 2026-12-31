"""Which model answers a classifier: the order config keys and files are read in."""

from pathlib import Path

import pytest

from chief.classifier_defs import ClassifierDef, ClassifierRegistry
from chief.classifier_models import JEV, ClassifierModels
from chief.classifiers import Classifier
from chief.config import ClassifierSettings
from tests.fakes import FakeProvider, typesafe_stub


def _own(models: dict[str, str]) -> dict[str, ClassifierSettings]:
    return {name: ClassifierSettings(model=model) for name, model in models.items()}


@pytest.mark.parametrize(
    ("own", "in_file", "role", "expected"),
    [
        ({}, None, None, None),
        ({}, None, "jev", "jev"),
        ({}, "haiku", "jev", "haiku"),
        ({}, "jev", "haiku", "jev"),
        ({"x": "sonnet"}, "haiku", "jev", "sonnet"),
        ({"x": "jev"}, "haiku", "haiku", "jev"),
        ({"other": "sonnet"}, None, "haiku", "haiku"),
    ],
)
def test_the_most_specific_first_model_wins(
    own: dict[str, str], in_file: str | None, role: str | None, expected: str | None
) -> None:
    definition = ClassifierDef("x", "d", ("A",), "p", in_file)
    models = ClassifierModels({"classifier": role} if role else {}, _own(own))
    assert models.first(definition, keyed=False) == expected


OLD = {"default_classifier": "cheap", "screen_fallback": "scr", "approval": "app"}


@pytest.mark.parametrize(
    ("roles", "screen", "auto_mode", "other"),
    [
        ({"default": "d"}, None, None, None),
        ({"default_classifier": "cheap"}, "cheap", "cheap", "cheap"),
        ({"screen_fallback": "scr"}, "scr", None, None),
        ({"approval": "app"}, None, "app", None),
        (OLD, "scr", "app", "cheap"),
        ({**OLD, "classifier_backup": "jev"}, "jev", "jev", "jev"),
    ],
)
def test_old_roles_are_the_backup_until_classifier_backup_is_set(
    roles: dict[str, str],
    screen: str | None,
    auto_mode: str | None,
    other: str | None,
) -> None:
    models = ClassifierModels(roles)
    names = ("injection-screen", "tool-approval", "wake-judge")
    assert tuple(map(models.backup, names)) == (screen, auto_mode, other)


SCREEN, AUTO, OTHER = "injection-screen", "tool-approval", "wake-judge"
APPROVAL = {"approval": "app"}
SCREEN_ROLE = {"screen_fallback": "scr"}
CHEAP = {"default_classifier": "cheap"}


@pytest.mark.parametrize(
    ("keyed", "name", "roles", "in_file", "before", "now"),
    [
        # Without a key an old role beats the file, as before ``jev`` was a name.
        (False, AUTO, APPROVAL, "file", ["app"], ["app"]),
        (False, AUTO, CHEAP, "file", ["file"], ["file", "cheap"]),
        (False, AUTO, SCREEN_ROLE, "file", ["file"], ["file", "live"]),
        (False, AUTO, OLD, None, ["app"], ["app"]),
        (False, SCREEN, SCREEN_ROLE, "file", ["scr"], ["scr"]),
        (False, SCREEN, CHEAP, "file", ["cheap"], ["cheap"]),
        (False, SCREEN, OLD, "file", ["scr"], ["scr"]),
        (False, SCREEN, APPROVAL, "file", ["file"], ["file", "live"]),
        (False, OTHER, OLD, "file", ["file"], ["file", "cheap"]),
        (False, OTHER, OLD, None, ["cheap"], ["cheap"]),
        (False, OTHER, {}, None, ["live"], ["live"]),
        # With one the file now beats ``jev``, which the notice at start tells.
        (True, AUTO, APPROVAL, "file", ["jev", "app"], ["file", "app"]),
        (True, SCREEN, SCREEN_ROLE, "file", ["jev", "scr"], ["file", "scr"]),
        (True, SCREEN, CHEAP, "file", ["jev", "cheap"], ["file", "cheap"]),
        (True, OTHER, CHEAP, "file", ["jev", "file"], ["file", "cheap"]),
        (True, AUTO, APPROVAL, None, ["jev", "app"], ["jev", "app"]),
        (True, SCREEN, OLD, None, ["jev", "scr"], ["jev", "scr"]),
        (True, OTHER, {}, None, ["jev", "live"], ["jev", "live"]),
        # Either new setting brings the new order; there was no "before" with it.
        (False, AUTO, {**APPROVAL, "classifier": "c"}, "file", None, ["file", "app"]),
        (False, AUTO, {**APPROVAL, "classifier": "c"}, None, None, ["c", "app"]),
        (False, SCREEN, {**OLD, "classifier_backup": "b"}, "file", None, ["file", "b"]),
        (False, SCREEN, {**OLD, "classifier_backup": "b"}, None, None, ["b"]),
        (True, SCREEN, {**OLD, "classifier": "c"}, None, None, ["c", "scr"]),
    ],
)
def test_who_is_asked_before_and_after_the_new_settings(
    tmp_path: Path,
    keyed: bool,
    name: str,
    roles: dict[str, str],
    in_file: str | None,
    before: list[str] | None,
    now: list[str],
) -> None:
    client, _ = typesafe_stub(lambda state, questions: 500)

    def order(own: dict[str, str]) -> list[str]:
        classifier = Classifier(
            FakeProvider([]),
            ClassifierRegistry(tmp_path),
            "live",
            typesafe=client if keyed else None,
            models=ClassifierModels(roles, _own(own)),
        )
        return list(classifier.order(ClassifierDef(name, "d", ("A",), "p", in_file)))

    assert order({}) == now
    assert order({name: "own"})[0] == "own"
    if before is not None and not (keyed and in_file):
        assert now[0] == before[0]


@pytest.mark.parametrize(
    ("keyed", "name", "roles", "in_file", "expected"),
    [
        (True, OTHER, {}, "file", "jev"),
        (True, OTHER, {"classifier": "c"}, "file", "c"),
        (True, OTHER, {"classifier": "c"}, "jev", "c"),
        (True, OTHER, {"classifier": "file"}, "file", None),
        (True, OTHER, {}, "jev", None),
        (True, OTHER, {}, None, None),
        (False, OTHER, {"classifier": "c"}, "file", "c"),
        (False, OTHER, {"classifier": "jev", **CHEAP}, "file", "cheap"),
        (False, OTHER, {"classifier": "jev", "default": "d"}, "file", "d"),
        (False, OTHER, {"classifier": "c"}, "jev", None),  # the backup answers
        (False, AUTO, {**APPROVAL, "classifier": "c"}, "file", "c"),
        (False, AUTO, {**APPROVAL, "classifier_backup": "b"}, "file", "b"),
        # The file answered before the update too, or an old role still does.
        (False, OTHER, {"classifier_backup": "b"}, "file", None),
        (False, OTHER, OLD, "file", None),
        (False, AUTO, APPROVAL, "file", None),
        (False, SCREEN, CHEAP, "file", None),
    ],
)
def test_the_model_a_file_keeps_from_answering(
    keyed: bool,
    name: str,
    roles: dict[str, str],
    in_file: str | None,
    expected: str | None,
) -> None:
    definition = ClassifierDef(name, "d", ("A",), "p", in_file)
    assert ClassifierModels(roles).displaced(definition, keyed=keyed) == expected
    settled = ClassifierModels(roles, _own({name: "own"}))
    assert settled.displaced(definition, keyed=keyed) is None


def test_settings_are_read_per_classifier() -> None:
    kept = ClassifierSettings(threshold=0.2)
    models = ClassifierModels(own={"x": kept})
    assert models.settings("x") is kept
    assert models.settings("y") == ClassifierSettings()


def test_a_classifier_with_only_scores_keeps_its_file_model() -> None:
    definition = ClassifierDef("x", "d", ("A",), "p", "haiku")
    models = ClassifierModels(own={"x": ClassifierSettings(thresholds={"leak": 0.2})})
    assert models.first(definition, keyed=False) == "haiku"
    # The file's model still answers, so it is what displaces ``jev``.
    assert models.displaced(definition, keyed=True) == JEV
