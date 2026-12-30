"""Which model answers a classifier: the order config keys and files are read in."""

import pytest

from chief.classifier_defs import ClassifierDef
from chief.classifier_models import ClassifierModels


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
    models = ClassifierModels({"classifier": role} if role else {}, own)
    assert models.first(definition) == expected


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
