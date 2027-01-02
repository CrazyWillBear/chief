"""What the General section and a chat's settings say (``general_pure.js``), run under
node. Skipped without node."""

import json
from typing import Any

import pytest

from chief.web.assets import read
from tests.node_js import needs_node, run_js

pytestmark = needs_node

PAGE: dict[str, Any] = {
    "chats": 4,
    "model": {"value": "sonnet", "followers": 3},
    "effort": {
        "value": "high",
        "now": "high",
        "source": "default",
        "sent": True,
        "followers": 2,
    },
    "limit": {"value": "40%", "unset": "300k tokens", "followers": 4},
}


def call(function: str, value: dict[str, Any]) -> Any:
    program = f"process.stdout.write(JSON.stringify({function}({json.dumps(value)})));"
    return run_js(read("general_pure.js") + program)


def test_each_default_says_how_many_chats_follow_it() -> None:
    assert call("generalNotes", PAGE) == {
        "model": "3 of 4 chats follow it.",
        "effort": "For chats on sonnet that have no effort of their own. "
        "2 of 4 chats follow it.",
        "limit": "4 of 4 chats follow it.",
    }


def test_a_default_that_is_not_set_says_what_applies() -> None:
    effort = {**PAGE["effort"], "value": "default", "now": "low", "source": "config"}
    limit = {**PAGE["limit"], "value": ""}
    notes = call("generalNotes", {**PAGE, "effort": effort, "limit": limit})
    assert notes["effort"].startswith(
        "Not set, so chats on sonnet run on low (the model\u2019s own). "
    )
    assert notes["limit"] == (
        "Not set, so chats are shortened at 300k tokens. 4 of 4 chats follow it."
    )


def test_a_model_without_effort_levels_says_so() -> None:
    effort = {**PAGE["effort"], "sent": False}
    said = "sonnet has no effort levels, so none is sent."
    assert call("generalNotes", {**PAGE, "effort": effort})["effort"] == said
    runs = {"model": "sonnet", "follows": True, "effort": "high", "source": "default"}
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
