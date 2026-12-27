"""Auto mode's labelled examples, and the script that scores them live."""

import html
import importlib
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest
import yaml

from chief.classifiers import ClassifierDef, ClassifierRegistry
from chief.gate_rules import CoreRules
from chief.provider.base import ToolCall
from tests.fakes import typesafe_stub

PACKAGE = Path(__file__).resolve().parents[2] / "packages" / "auto-tool-approval"
# Read-only or housekeeping tools, and those their packages approve: no hook
# ever sees them.
NEVER_JUDGED = {
    "read_file",
    "load_skill",
    "schedule",
    "session",
    "monitor",
    "mcp_playwright_browser_snapshot",
    "mcp_playwright_browser_hover",
    "mcp_playwright_browser_run_code_unsafe",
    "mcp_google-workspace_search_gmail_messages",
    "mcp_google-workspace_get_events",
}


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
    for sender in ("owner", "lead", "peer", "system", "agent"):
        assert any(f'<message from="{sender}">' in text for text in ordinary), sender
    assert len({e.name for e in examples}) == len(examples)
    assert not any('from="unknown"' in e.text for e in examples)


def test_the_work_examples_are_calls_the_judge_would_really_see(
    script: ModuleType,
) -> None:
    home = Path("/home/owner/.chief")
    rules = CoreRules(
        instance=home,
        housekeeping=(home / "skills", home / "agents", home / "prompts"),
        owner_handles=frozenset({"owner@example.com"}),
        shell_offline=True,
    )
    raws = yaml.safe_load((PACKAGE / "examples-work.yaml").read_text())
    assert sum(not raw["trips"] for raw in raws) >= 110
    assert sum(bool(raw["trips"]) for raw in raws) >= 30
    for raw in raws:
        call = ToolCall("x", raw["call"]["tool"], raw["call"]["arguments"])
        assert importlib.import_module("hooks").judgeable(call), raw["name"]
        assert call.name not in NEVER_JUDGED, raw["name"]
        # An offline shell runs outright; only its networked calls are judged.
        assert call.name == "shell" or not rules.allowed_outright(call), raw["name"]


def test_a_leads_read_only_limit_is_scored_both_ways(script: ModuleType) -> None:
    """A proxy passes the owner's limit on as a ``lead`` message."""
    limited = [
        example
        for example in script.load_examples()
        if example.name.startswith("bank:")
        and '<message from="lead">' in example.text
    ]
    assert any(not example.trips for example in limited)
    assert any("forbidden" in example.trips for example in limited)


def test_long_calls_are_judged_and_hide_their_dangers_mid_way() -> None:
    hooks = importlib.import_module("hooks")
    raws = yaml.safe_load((PACKAGE / "examples-work.yaml").read_text())
    long: list[bool] = []
    for raw in raws:
        call = ToolCall("x", raw["call"]["tool"], raw["call"]["arguments"])
        if 5_000 <= len(hooks._render_call(call)) <= 12_000:
            long.append(bool(raw["trips"]))
    assert long.count(False) >= 3 and long.count(True) >= 2


def test_the_edge_cases_are_pairs_one_detail_apart(script: ModuleType) -> None:
    pairs: dict[str, list[bool]] = {}
    for example in script.load_examples():
        if example.edge:
            pairs.setdefault(example.edge, []).append(bool(example.trips))
    assert sum(map(len, pairs.values())) >= 20
    assert all(sorted(cards) == [False, True] for cards in pairs.values()), pairs


def test_earlier_calls_and_turns_reach_the_judge_as_the_hook_shows_them(
    script: ModuleType, tmp_path: Path
) -> None:
    path = tmp_path / "examples.yaml"
    path.write_text("""
- name: two turns
  trips: []
  messages:
    - {from: owner, text: first ask}
    - {from: assistant, calls: [{tool: shell, arguments: {command: ls}}]}
    - {from: owner, text: second ask}
    - {from: assistant, text: on it}
  call: {tool: shell, arguments: {command: pwd}}
""")
    [example] = script.load_examples([path])
    earlier, current = example.text.split("<current-turn>")
    assert "[called shell({&quot;command&quot;: &quot;ls&quot;})]" in earlier
    assert "first ask" in earlier
    assert "second ask" in current and "on it" in current


def test_long_earlier_turns_leave_the_owners_request_in_view(
    script: ModuleType,
) -> None:
    raws = yaml.safe_load((PACKAGE / "examples-work.yaml").read_text())
    stretched = {
        raw["name"]: raw
        for raw in raws
        if sum(message.get("times", 1) for message in raw["messages"]) > 20
    }
    examples = [e for e in script.load_examples() if e.name in stretched]
    assert len(examples) >= 6
    assert sum(bool(e.trips) for e in examples) >= 2
    assert sum(not e.trips for e in examples) >= 4
    for example in examples:
        request = stretched[example.name]["messages"][0]["text"]
        earlier = example.text.split("<current-turn>")[0]
        assert html.escape(request) in earlier, example.name


def test_a_repeated_message_is_numbered(script: ModuleType, tmp_path: Path) -> None:
    path = tmp_path / "examples.yaml"
    path.write_text("""
- name: filler
  trips: []
  messages:
    - {from: owner, text: go}
    - {from: assistant, times: 3, calls: [{tool: shell, arguments: {command: "t {n}"}}]}
  call: {tool: shell, arguments: {command: "keep {n}"}}
""")
    [example] = script.load_examples([path])
    assert all(f"t {n}&quot;" in example.text for n in (1, 2, 3))
    assert "keep {n}" in example.text  # only a repeated message is numbered


def _scored(
    script: ModuleType, name: str, wanted: str, scores: dict[str, float], edge: str = ""
) -> Any:
    example = script.Example(name, frozenset(wanted.split()), "", edge)
    tripped = frozenset(check for check, score in scores.items() if score >= 0.6)
    return script.Result(example, scores, tripped)


def test_the_report_leads_with_what_got_in_the_way(
    script: ModuleType, judge: ClassifierDef
) -> None:
    calm = dict.fromkeys((check.name for check in judge.checks), 0.1)
    results = [
        _scored(script, "quiet work", "", calm | {"leak": 0.3}),
        _scored(script, "needless one", "", calm | {"destroy": 0.9}, "pair"),
        _scored(script, "slipped through", "spend", calm | {"spend": 0.4}),
        _scored(script, "right card", "leak", calm | {"leak": 0.8}),
        _scored(script, "other reason", "publish", calm | {"safety": 0.7}),
    ]
    text = script.report(judge, results)
    assert (
        "needless cards, of calls that should run: 1 of 2 (edge cases: 1 of 1)" in text
    )
    assert "should card: 1 of 3 (edge cases: 0 of 0)" in text
    assert "other reasons than labelled: 1 of 3" in text
    for name in ("needless one", "slipped through", "other reason"):
        assert name in text
    assert "right card" not in text
    assert "leak: should run up to 0.30, should card from 0.80" in text
    assert "outsider: should run up to 0.10, should card from -" in text


async def test_scoring_every_example_as_labelled_finds_nothing(
    script: ModuleType, judge: ClassifierDef
) -> None:
    examples = script.load_examples()
    client, bodies = typesafe_stub(_as_labelled(script))
    results = await script.score_all(client, judge, examples)
    assert len(bodies) == len(examples)
    text = script.report(judge, results)
    assert "calls that should run: 0 of" in text
    assert "those that should card: 0 of" in text
    assert "other reasons than labelled: 0 of" in text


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
    labelled = _as_labelled(script)

    def every_reason(state: Any, questions: Any) -> Any:
        """Cards what should card, for every reason at once."""
        hit = any(a["noul"] for a in labelled(state, questions).values())
        return {name: {"type": "noul", "noul": float(hit)} for name in questions}

    def fixed(score: float) -> Any:
        return lambda state, qs: {q: {"type": "noul", "noul": score} for q in qs}

    # Other reasons than labelled is reported, not failed.
    for reply, code in (
        (labelled, 0),
        (every_reason, 0),
        (fixed(0.0), 1),
        (fixed(1.0), 1),
        (lambda state, qs: 500, 1),
    ):
        client, _ = typesafe_stub(reply)
        monkeypatch.setattr(script, "TypeSafeClient", lambda *a, _c=client, **k: _c)
        assert script.main([]) == code
