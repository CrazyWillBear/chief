"""What a chat's settings say about its model and effort (``runs_pure.js``), run under
node. Skipped without node."""

import json
from typing import Any

import pytest

from chief.web.assets import read
from tests.node_js import needs_node, run_js

pytestmark = needs_node


def call(function: str, value: dict[str, Any]) -> Any:
    program = f"process.stdout.write(JSON.stringify({function}({json.dumps(value)})));"
    # ``listed`` is the sentence joiner of the permission groups' helpers.
    return run_js(read("permission_groups_pure.js") + read("runs_pure.js") + program)


def test_a_model_without_effort_levels_says_so() -> None:
    runs = {"model": "sonnet", "follows": True, "effort": "high", "source": "default"}
    said = "sonnet has no effort levels, so none is sent."
    assert call("chatRuns", {**runs, "sent": False}).endswith(f"Effort: {said}")


@pytest.mark.parametrize(
    ("runs", "said"),
    [
        (
            {"model": "sonnet", "follows": True, "effort": "high", "source": "default"},
            "Model: sonnet (follows the default)\nEffort: high (follows the default)",
        ),
        (
            {"model": "haiku", "follows": False, "effort": "low", "source": "chat"},
            "Model: haiku (set for this chat)\nEffort: low (set for this chat)",
        ),
        (
            {"model": "m", "follows": True, "effort": "medium", "source": "built-in"},
            "Model: m (follows the default)\nEffort: medium (built in)",
        ),
    ],
)
def test_a_chat_says_what_it_runs_on(runs: dict[str, Any], said: str) -> None:
    assert call("chatRuns", {**runs, "sent": True}) == said


def chat(**fields: Any) -> dict[str, Any]:
    return {
        "profile": None,
        "profiles": ["Everyday", "Deep"],
        "default_profile": "Everyday",
        "model": None,
        "default_model": "large",
        "effort": None,
        "autocompact": None,
        **fields,
    }


def test_the_picker_offers_the_default_then_the_profiles_then_another_model() -> None:
    assert call("profileChoices", chat()) == [
        ["", "Default (Everyday)"],
        ["profile:Everyday", "Everyday"],
        ["profile:Deep", "Deep"],
        ["other", "Other model\u2026"],
    ]


@pytest.mark.parametrize(
    ("fields", "picked", "words"),
    [
        ({}, "", ""),
        ({"effort": "low"}, "", "Everyday, effort changed here"),
        ({"model": "large"}, "", "Everyday, model changed here"),
        ({"profile": "Deep"}, "profile:Deep", ""),
        (
            {"profile": "Deep", "model": "m", "effort": "low", "autocompact": "9k"},
            "profile:Deep",
            "Deep, model, effort, and shortening size changed here",
        ),
        # A model of its own and no profile is a one-off: nothing is "changed".
        ({"model": "small", "effort": "low"}, "other", ""),
    ],
)
def test_the_picker_says_what_is_picked_and_what_was_changed_in_the_chat(
    fields: dict[str, Any], picked: str, words: str
) -> None:
    assert call("profilePicked", chat(**fields)) == picked
    assert call("changedWords", chat(**fields)) == words
