"""The subagent definition file: reading it, and changing only what is asked."""

import pytest

from chief.subagents.definition import (
    DefinitionError,
    parse_definition,
    with_values,
)

TEXT = """\
---
name: helper  # the one
description: >
  Helps with
  things
tools:
  - read_file
permission_groups: [readonly]
extra: kept
---

Do it.
"""


def test_only_the_named_keys_and_the_body_change() -> None:
    new = with_values(
        TEXT,
        {"description": "New: words", "permission_groups": None, "model": "Deep"},
        "Other.\n\nTwo.",
    )

    assert new == (
        "---\n"
        "name: helper  # the one\n"
        'description: "New: words"\n'
        "tools:\n"
        "  - read_file\n"
        "extra: kept\n"
        'model: "Deep"\n'
        "---\n\nOther.\n\nTwo.\n"
    )


def test_nothing_asked_changes_nothing() -> None:
    assert with_values(TEXT, {}) == TEXT
    assert with_values(TEXT, {"model": None}) == TEXT


def test_a_change_that_would_change_something_else_is_refused() -> None:
    flow = "---\n{name: a, description: b}\n---\nDo it.\n"

    assert with_values(flow, {"model": "Deep"}) is None


def test_a_definition_is_built_from_nothing() -> None:
    new = with_values("---\n---\n", {"name": "yes"}, "Do it.")

    assert new is not None
    definition = parse_definition(new, "other")
    assert (definition.name, definition.system_prompt) == ("yes", "Do it.")


def test_text_with_no_frontmatter_is_an_error() -> None:
    with pytest.raises(DefinitionError, match="frontmatter"):
        parse_definition("Do it.", "a")
