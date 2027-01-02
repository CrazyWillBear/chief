"""The message box's pure helpers (``composer_pure.js``), run under node. Skipped
without node."""

import json
from typing import Any

from chief.web.assets import read
from tests.node_js import needs_node, run_js

pytestmark = needs_node


def js(expression: str) -> Any:
    """Evaluate an expression against the helpers."""
    return run_js(
        read("permission_groups_pure.js")
        + read("runs_pure.js")
        + read("composer_pure.js")
        + f"\nprocess.stdout.write(JSON.stringify({expression}));"
    )


def room(used: int, limit: int) -> Any:
    return js(f"roomLeft({{used: {used}, limit: {limit}}})")


def test_room_is_what_is_left_and_stays_between_none_and_all() -> None:
    assert room(280_000, 400_000) == 30
    assert room(0, 400_000) == 100
    assert room(400_000, 400_000) == 0
    assert room(900_000, 400_000) == 0
    assert room(5, 0) == 0
    assert js("roomLeft(null)") is None


def test_only_a_reached_limit_shows_no_room() -> None:
    assert room(398_500, 400_000) == 1
    assert room(399_999, 400_000) == 1


def test_room_says_soon_once_it_is_nearly_out() -> None:
    assert js("[roomWords(null), roomWords(30), roomWords(11)]") == [
        "Room not known yet",
        "30% room left",
        "11% room left",
    ]
    assert js("[roomWords(10), roomWords(0)]") == [
        "10% room left, shortens soon",
        "0% room left, shortens soon",
    ]


def frame(**fields: Any) -> str:
    return json.dumps(
        {
            "model": None,
            "default_model": "large",
            "profile": None,
            "default_profile": "Everyday",
            "running": "large",
            "spent": False,
            "effort": None,
            "effort_now": "medium",
            "effort_source": "built-in",
            "effort_sent": True,
            **fields,
        }
    )


def button(later: bool = False, **fields: Any) -> list[str]:
    line = js(f"modelLine({frame(**fields)}, {json.dumps(later)})")
    return [line["name"], line["line"]]


def test_the_model_button_says_both_and_whose_they_are() -> None:
    assert button() == ["large", "Default (Everyday), medium effort"]
    assert button(model="small", running="small") == [
        "small",
        "This chat only, medium effort",
    ]
    assert button(effort="low", effort_now="low") == [
        "large",
        "Default (Everyday), changed here, low effort",
    ]
    assert button(profile="Deep") == ["large", "Deep, medium effort"]
    assert button(effort_now="off") == ["large", "Default (Everyday), effort off"]
    none = "Default (Everyday), no effort levels"
    assert button(effort_sent=False) == ["large", none]
    assert button(later=True) == ["large", "From the next reply"]


def test_the_model_button_follows_a_spent_budget() -> None:
    assert button(spent=True, running="cheap") == [
        "cheap",
        "Budget spent, medium effort",
    ]
    assert button(spent=True, running=None) == ["large", "Budget spent, no replies"]


def run(status: str, outcome: str | None = None, **fields: Any) -> dict[str, Any]:
    return {"status": status, "outcome": outcome, **fields}


def summary(*runs: dict[str, Any]) -> str:
    said = js(f"runsSummary({json.dumps(runs)})")
    return ", ".join(filter(None, [said["head"], said["attention"]]))


def test_one_sentence_for_the_subagents() -> None:
    working, done = run("working"), run("finished", "finished")
    asks = run("needs_ok")
    assert summary(working) == "1 subagent working"
    assert summary(working, run("queued"), run("asked")) == "3 subagents working"
    assert summary(working, done) == "2 subagents, 1 still working"
    assert summary(done, done) == "2 subagents finished"
    assert summary(done, run("cancelled", "cancelled")) == "2 subagents stopped"
    assert summary(working, asks, done) == "3 subagents, 1 needs your OK"
    failed = [run(o, o) for o in ("failed", "timed_out", "budget", "squad")]
    assert summary(asks, asks, *failed) == (
        "6 subagents, 2 need your OK, 4 didn't finish"
    )


def test_every_status_has_words_and_a_mark_of_the_chat_lists_own() -> None:
    assert js("RUN_STATES") == {
        "working": ["Working", "working"],
        "queued": ["Waiting its turn", "waiting"],
        "asked": ["Asked chief", "waiting"],
        "needs_ok": ["Needs your OK", "needs_you"],
        "finished": ["Finished", "done"],
        "failed": ["Failed", "error"],
        "timed_out": ["Ran out of time", "error"],
        "cancelled": ["Cancelled", "stopped"],
        "budget": ["Stopped by the budget", "stopped"],
        "squad": ["Stopped by the squad", "stopped"],
    }


def test_sizes_and_times_are_short() -> None:
    assert js(
        "[0, 850, 8400, 48200, 280000, 999600, 1000000, 1500000].map(shortTokens)"
    ) == ["0", "850", "8.4k", "48k", "280k", "1M", "1M", "1.5M"]
    assert js("[-3, 59, 60, 3599, 3720].map(spanOfTime)") == [
        "0 sec",
        "59 sec",
        "1 min",
        "59 min",
        "1 h 2 min",
    ]


def meta(now: int, **fields: Any) -> str:
    said: str = js(
        f"runMeta({json.dumps({'ended': None, 'started': 100, **fields})}, {now})"
    )
    return said


def test_a_rows_time_and_tokens() -> None:
    assert meta(340, status="working", tokens=48_200) == "4 min, 48k used"
    assert meta(900, status="finished", ended=160, tokens=100) == "1 min, 100 used"
    assert meta(340, status="queued", tokens=0) == "Not started"
    assert meta(340, status="queued", tokens=100) == "4 min, 100 used"


def test_parts_are_scaled_to_add_up_to_the_total_in_their_own_order() -> None:
    weights = "{summary: 1, people: 1, prompt: 1, results: 0, new: 5}"
    parts = js(f"roomParts({weights}, 1000)")
    assert [p["key"] for p in parts] == ["prompt", "people", "summary"]
    assert [p["tokens"] for p in parts] == [333, 334, 333]
    assert parts[0]["name"] == "Chief\u2019s own prompt"
    assert js("roomParts(null, 1000)") == []
    assert js("roomParts({}, 1000)") == []


def test_every_part_has_a_name_and_they_add_up() -> None:
    weights = (
        "{prompt: 7, files: 11, notes: 13, tools: 17, people: 19, replies: 23, "
        "results: 29, summary: 31}"
    )
    parts = js(f"roomParts({weights}, 123457)")
    assert len(parts) == 8
    assert all(p["name"] for p in parts)
    assert sum(p["tokens"] for p in parts) == 123_457
