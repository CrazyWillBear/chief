"""Approval cards as the web page shows them: the real card builders, through the
real frame, into ``cardParts`` under node. Skipped without node."""

import asyncio
import json
from asyncio import Future, new_event_loop
from typing import Any

import pytest

from chief.agent.mcp_hide import glob_question
from chief.approvals import Approval, Card
from chief.card_frame import card_frame, tagged
from chief.cron.tools import _approve_command
from chief.gate_text import card_question, network_card_question
from chief.provider.base import ToolCall
from chief.tools import ToolContext
from chief.web.assets import read
from tests.node_js import needs_node, run_js

pytestmark = needs_node
_LOOP = new_event_loop()


def frame_of(question: str, card_id: int = 3) -> dict[str, object]:
    return card_frame(Card(card_id, "web:main", question, Future(loop=_LOOP)))


def card(question: str, card_id: int = 3) -> Any:
    # The frame as the stream sends it: strict JSON, or the page drops it.
    sent = json.dumps(frame_of(question, card_id), allow_nan=False)
    return run_js(
        read("buffers_pure.js")
        + read("tools_pure.js")
        + f"process.stdout.write(JSON.stringify(cardParts({sent})));"
    )


def gate(name: str, args: dict[str, Any], **kind: Any) -> Any:
    return card(card_question(ToolCall("c", name, args), 3, **kind))


def scheduled(spec: str, command: str) -> Any:
    asked: list[str] = []

    async def ask(context: ToolContext, question: Any, call: str) -> Approval:
        asked.append(question(1))
        return Approval.DENY

    context = ToolContext(thread_key="web:main", channel="web")
    asyncio.run(_approve_command(ask, context, spec, command))
    return card(asked[0], 1)


def test_a_card_shows_the_call_as_it_is_and_what_always_saves() -> None:
    assert gate("shell", {"command": "git push"}, saves="shell(git *)") == {
        "title": "Run this command?",
        "ref": "Request #3, shell",
        "detail": [["", "git push"]],
        "note": "Either always answer will cover 'shell(git *)'.",
        "always": True,
    }


@pytest.mark.parametrize(
    ("chat", "shown"),
    [
        ("+15550100", "+15550100"),
        ("0a1b" * 8, f"{'0a1b' * 8} (Group 0a1b)"),
        ("a\u202eb@example.com", "a\\u{202e}b@example.com"),
    ],
    ids=["named-by-handle", "named-otherwise", "hidden-character"],
)
def test_a_reply_card_names_its_chat_by_key_then_sidebar_name(
    chat: str, shown: str
) -> None:
    parts = gate("reply", {"text": "hi"}, to=chat)
    assert parts["detail"] == [["to chat", shown], ["text", "hi"]]


def test_a_once_only_card_offers_no_always() -> None:
    parts = gate("update", {}, once_only=True)
    assert not parts["always"]
    assert parts["note"] == "This can only be allowed once at a time."


def test_nothing_in_a_scheduled_command_is_taken_out_of_the_card() -> None:
    command = "find ~/cache / no 1  -delete (#1)? yes 1"
    parts = scheduled("@daily", command)
    assert parts["detail"] == [["when", "@daily"], ["command", command]]
    assert parts["title"] == "Schedule this command?" and not parts["always"]
    assert "unattended" in parts["note"]


def test_a_saved_rule_cannot_cut_the_card_short() -> None:
    saves = 'mcp_mail_send(to="a (#3)? b")'
    parts = gate("mcp_mail_send", {"to": "a (#3)? b"}, saves=saves)
    assert parts["always"] and parts["detail"] == [["to", "a (#3)? b"]]
    assert repr(saves) in parts["note"]


def test_the_network_and_hide_cards_show_their_parts() -> None:
    shell = ToolCall("c", "shell", {"command": "curl x"})
    network = card(network_card_question(shell, "/tmp", 3, saves=("shell: curl",)))
    assert network["title"] == "Allow network access?"
    assert network["detail"] == [["command", "curl x"], ["folder", "/tmp"]]
    assert "'shell: curl'" in network["note"] and network["always"]
    hidden = card(glob_question("web:a", ("mcp_x_*",), 3, "hide"))
    assert hidden["detail"][0] == ["session", "web:a"]
    assert "mcp_x_*" in hidden["detail"][1][1] and not hidden["always"]


def test_numbers_are_shown_exactly_and_odd_ones_do_not_lose_the_card() -> None:
    args = {"id": 1187654321098765432, "a": float("nan"), "b": float("inf")}
    assert gate("mcp_x", args)["detail"] == [
        ["id", "1187654321098765432"],
        ["a", "NaN"],
        ["b", "Infinity"],
    ]


def test_argument_names_are_shown_exactly() -> None:
    args = {"to": "1", "to_": "2", "mcp_to": "3", "_": "4"}
    assert [name for name, _ in gate("mcp_x", args)["detail"]] == list(args)


def test_hidden_characters_are_spelled_out() -> None:
    hidden = "\u202e\u200b\r\u00a0\u3164\u115f\uffa0\u2800\u034f\ufe0f\U000e0101"
    [[_, shown]] = gate("edit_file", {"text": f"é 😀\n{hidden}"})["detail"]
    assert shown == "é 😀\n" + "".join(f"\\u{{{ord(c):x}}}" for c in hidden)


def test_tools_with_the_same_plain_name_are_told_apart() -> None:
    refs = [gate(name, {})["ref"] for name in ("edit_file", "mcp_edit_file")]
    assert refs == ["Request #3, edit_file", "Request #3, mcp_edit_file"]


def test_an_unfamiliar_card_is_shown_whole() -> None:
    parts = card("approve rm_rf (#3)? yes 3 / no 3")
    assert parts["detail"] == [["", "approve rm_rf (#3)? yes 3 / no 3"]]
    assert parts["always"]


def test_a_members_card_names_the_member_and_shows_the_call_unchanged() -> None:
    question = card_question(ToolCall("c", "shell", {"command": "git push"}), 3)
    assert card(tagged(question, "member a")) == card(question) | {
        "title": "Member a: Run this command?",
        "hereIn": "member a",
    }
