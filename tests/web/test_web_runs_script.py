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
    return run_js(read("runs_pure.js") + program)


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
