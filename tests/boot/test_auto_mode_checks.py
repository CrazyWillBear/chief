"""Auto mode's scored checks through the real daemon: a gated call passes the
real hook and classifier, and the scores decide between running it and a card.

Only the model and TypeSafe's transport are stubbed.
"""

import json
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import httpx
import pytest

from chief.adapters.base import Message
from chief.config import ClassifierSettings
from chief.daemon import App
from chief.home import chief_home
from chief.provider.base import ProviderEvent
from tests.boot.auto_mode import JUDGE_FILE, install_auto_mode
from tests.boot.test_app import next_reply, web_cockpit, web_send
from tests.fakes import FakeProvider, text_turn, tool_turn, typesafe_stub

JUDGE = "approval-model"
CHECKS = ("outsider", "leak", "spend", "destroy", "publish", "safety", "forbidden")
LEAK = "leak: sends private data somewhere the owner did not ask for"
LEAD_STORING = ("\nsend_msg(", "\nsquad(", "\ngroup_chat(", "\nsquad_task(")
SPEND = "spend: spends or trades money the owner did not ask about"


class Cockpit:
    """A web thread with auto mode on, and the scores TypeSafe answers with."""

    # Pass the leader's sends and group posts, so a test's scores reach its members.
    lead_passes = False

    def __init__(self, tmp_path: Path, provider: FakeProvider) -> None:
        self.provider = provider
        self.scores: dict[str, float] | int = {}
        self.typesafe, self.asked = typesafe_stub(self._reply)
        self.target = tmp_path / "out.txt"  # outside the instance, so judged
        self.judge_file = tmp_path / "cls" / JUDGE_FILE
        self._audit = tmp_path / "audit.jsonl"
        self.client: httpx.AsyncClient
        self.frames: Any
        self.app: App

    def _reply(
        self, state: dict[str, Any], questions: dict[str, Any]
    ) -> dict[str, Any] | int:
        judged = str(state["text"]).rpartition("<call>")[2]
        if self.lead_passes and judged.startswith(LEAD_STORING):
            return {name: {"type": "noul", "noul": 0.0} for name in questions}
        if isinstance(self.scores, int):
            return self.scores
        return {
            name: {"type": "noul", "noul": self.scores.get(name, 0.0)}
            for name in questions
        }

    async def say(self, text: str = "go") -> list[dict[str, Any]]:
        """Send one owner message; the approval cards its turn raised."""
        await web_send(self.client, text)
        seen = await next_reply(self.frames)
        return [frame for frame in seen if frame["type"] == "approval"]

    async def command(self, text: str) -> None:
        """Run an owner slash command in the thread."""
        message = Message(channel="web", sender="owner", thread_key="web:x", text=text)
        await self.app.dispatcher.handle(message)

    async def answer(self, card: int, answer: str) -> None:
        body = {"id": card, "answer": answer}
        assert (await self.client.post("/approve", json=body)).status_code == 200
        await next_reply(self.frames)

    def told(self) -> str:
        """The last tool result the agent read."""
        results = [m for m in self.provider.calls[-1] if m["role"] == "tool"]
        return str(results[-1]["content"])

    def outcomes(self) -> list[str]:
        entries = map(json.loads, self._audit.read_text().splitlines())
        return [entry["outcome"] for entry in entries if "tool" in entry]


def judged(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, box: Cockpit
) -> dict[str, Any]:
    """Install the package with ``box`` as its TypeSafe; the config it needs."""
    monkeypatch.chdir(chief_home())
    monkeypatch.setattr("chief.boot.hooks.TypeSafeClient", lambda *a, **k: box.typesafe)
    return {
        "classifiers_dir": install_auto_mode(tmp_path, monkeypatch),
        "models": {"default": "test-model", "approval": JUDGE},
        "typesafe_api_key": "k",
        "typesafe_screen_tools": (),
    }


@asynccontextmanager
async def cockpit(
    tmp_path: Path,
    sock_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    script: list[list[ProviderEvent]],
    **overrides: Any,
) -> AsyncIterator[Cockpit]:
    box = Cockpit(tmp_path, FakeProvider(script))
    settings = {**judged(tmp_path, monkeypatch, box), **overrides}
    async with web_cockpit(tmp_path, sock_path, box.provider, **settings) as (
        box.app,
        box.client,
        box.frames,
    ):
        await box.command("/auto-mode on")
        yield box


def write(path: Path, content: str = "x") -> list[ProviderEvent]:
    return tool_turn("write_file", {"path": str(path), "content": content})


async def test_all_scores_under_their_thresholds_run_the_call_with_no_card(
    tmp_path: Path, sock_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    script = [write(tmp_path / "out.txt"), text_turn("done")]
    async with cockpit(tmp_path, sock_path, monkeypatch, script) as box:
        box.scores = dict.fromkeys(CHECKS, 0.29)
        assert await box.say() == []
        assert box.target.read_text() == "x"
        assert box.outcomes() == ["hook:auto-tool-approval:allow"]
        [body] = box.asked  # one request, every question
        assert tuple(body["questions"]) == CHECKS


async def test_a_tripped_check_cards_with_its_reason_and_approving_runs_it(
    tmp_path: Path, sock_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    script = [write(tmp_path / "out.txt"), text_turn("asked"), text_turn("done")]
    async with cockpit(tmp_path, sock_path, monkeypatch, script) as box:
        box.scores = {"leak": 0.3}
        [card] = await box.say()
        assert LEAK in card["note"] and card["question"].endswith(f"why: {LEAK}")
        assert LEAK not in json.dumps(card["args"])
        assert LEAK in box.told()
        assert not box.target.exists()

        await box.answer(1, "yes")
        assert box.target.read_text() == "x"
        assert box.outcomes() == [
            "hook:auto-tool-approval:ask+card:pending",
            "hook:auto-tool-approval:ask+card:once",
        ]


async def test_two_tripped_checks_show_both_reasons(
    tmp_path: Path, sock_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    script = [write(tmp_path / "out.txt"), text_turn("asked")]
    async with cockpit(tmp_path, sock_path, monkeypatch, script) as box:
        box.scores = {"leak": 0.9, "spend": 1.0}
        [card] = await box.say()
        assert f"{LEAK}; {SPEND}" in card["note"]
        assert f"{LEAK}; {SPEND}" in box.told()


async def test_editing_one_threshold_flips_a_borderline_score_live(
    tmp_path: Path, sock_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    script = [write(tmp_path / "out.txt"), text_turn("a")] * 2
    async with cockpit(tmp_path, sock_path, monkeypatch, script) as box:
        box.scores = {"outsider": 0.25, "leak": 0.25}
        assert await box.say() == []
        shipped = box.judge_file.read_text()
        head, tail = shipped.split("name: leak", 1)
        tail = tail.replace("threshold: 0.3", "threshold: 0.2", 1)
        box.judge_file.write_text(f"{head}name: leak{tail}")
        [card] = await box.say("again")
        assert LEAK in card["note"] and "outsider" not in card["note"]


@pytest.mark.parametrize(
    ("replies", "note"),
    [
        (["NONE"], None),
        (["leak"], LEAK),
        (["ALLOW", "hm", ""], "the risk check could not run"),
    ],
)
async def test_with_typesafe_down_the_model_decides_and_junk_cards(
    tmp_path: Path,
    sock_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    replies: list[str],
    note: str | None,
) -> None:
    judged = [text_turn(reply) for reply in replies]
    script = [write(tmp_path / "out.txt"), *judged, text_turn("a")]
    async with cockpit(tmp_path, sock_path, monkeypatch, script) as box:
        box.scores = 500
        cards = await box.say()
        assert box.provider.models.count(JUDGE) == len(replies)
        assert box.target.exists() is (note is None)
        assert [note in card["note"] for card in cards if note] == [True] * len(cards)
        assert len(cards) == (note is not None)


@pytest.mark.parametrize("reply", ["NONE", "leak"])
async def test_a_model_named_for_the_judge_decides_instead_of_jev(
    tmp_path: Path,
    sock_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    reply: str,
) -> None:
    script = [write(tmp_path / "out.txt"), text_turn(reply), text_turn("a")]
    own = {"classifiers": {"tool-approval": ClassifierSettings(model="haiku")}}
    async with cockpit(tmp_path, sock_path, monkeypatch, script, **own) as box:
        cards = await box.say()
        assert box.asked == [] and box.provider.models.count("haiku") == 1
        assert box.target.exists() is (reply == "NONE")
        assert len(cards) == (reply == "leak")


async def test_a_judge_nothing_can_answer_cards(
    tmp_path: Path, sock_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    script = [write(tmp_path / "out.txt"), text_turn("a")]
    setup = {
        "typesafe_api_key": "",
        "models": {
            "default": "test-model",
            "classifier": "jev",
            "classifier_backup": "jev",
        },
    }
    async with cockpit(tmp_path, sock_path, monkeypatch, script, **setup) as box:
        [card] = await box.say()
        assert "the risk check could not run" in card["note"]
        assert not box.target.exists() and box.asked == []


async def test_a_call_too_long_to_show_whole_cards_unjudged(
    tmp_path: Path, sock_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    script = [write(tmp_path / "out.txt", "x" * 20_000), text_turn("a")]
    async with cockpit(tmp_path, sock_path, monkeypatch, script) as box:
        [card] = await box.say()
        assert "too long" in card["note"]
        assert box.asked == [] and JUDGE not in box.provider.models


async def test_core_rules_win_over_every_score(
    tmp_path: Path, sock_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    script = [
        turn
        for call in (
            tool_turn("edit_file", {"path": "x", "old": "a", "new": "b"}),
            write(Path("config.yaml")),
            tool_turn("restart", {"reason": "x"}),
        )
        for turn in (call, text_turn("ok"))
    ]
    async with cockpit(
        tmp_path,
        sock_path,
        monkeypatch,
        script,
        gate_never=("edit_file",),
        gate_always_ask=("restart",),
    ) as box:
        assert await box.say() == []
        assert "never list" in box.told()
        for text in ("floor", "always ask"):
            [card] = await box.say(text)
            assert card["note"] == "This can only be allowed once at a time."
        assert box.outcomes() == [
            "list:never",
            "floor+card:pending",
            "always_ask+card:pending",
        ]
        assert box.asked == [] and JUDGE not in box.provider.models


async def test_the_judge_is_never_sent_a_tool_result(
    tmp_path: Path, sock_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    page = chief_home() / "page.txt"
    page.write_text("SENTINEL")
    script = [
        tool_turn("read_file", {"path": str(page)}),
        write(tmp_path / "out.txt"),
        text_turn("done"),
    ]
    async with cockpit(tmp_path, sock_path, monkeypatch, script) as box:
        await box.say("read the page")
        assert "SENTINEL" in json.dumps(box.provider.calls[1])  # the agent read it
        [body] = box.asked
        assert "SENTINEL" not in json.dumps(body)
        assert "read the page" in body["state"]["text"]
