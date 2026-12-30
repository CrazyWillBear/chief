"""A card's web frame, and the tag that names the squad member it is from."""

import asyncio

from chief.approvals import Card
from chief.card_frame import CallQuestion, card_frame, noted, tagged
from chief.gate_text import card_question
from chief.provider.base import ToolCall

CALL = ToolCall("c", "shell", {"command": "git push", "tries": 2})


async def test_a_tag_names_the_member_and_leaves_the_call_alone() -> None:
    plain = card_question(CALL, 3, saves="shell(git *)")
    card = Card(3, "web:a", plain, asyncio.Future(), "web")
    before = card_frame(card)
    assert before["thread"] == "web:a" and before["title"] == "Run this command?"

    card.shown_in, card.shown_as = "web:lead", tagged(plain, "member a")

    after = card_frame(card)
    assert after == before | {
        "thread": "web:lead",
        "question": f"member a: {plain}",
        "title": "Member a: Run this command?",
        "here_in": "member a",
    }
    assert after["args"] == [("command", "git push"), ("tries", "2")]


def test_a_tag_cannot_break_out_of_its_line() -> None:
    assert tagged("ok?", "member a\nmember  b") == "member a member b: ok?"


def test_a_leaders_note_goes_last_and_never_into_the_arguments() -> None:
    plain = card_question(CALL, 3, reason="leak: private data")
    assert isinstance(plain, CallQuestion)
    text = noted(plain, "needed for\nthe  release")
    assert isinstance(text, CallQuestion)
    assert text == f"{plain}\nleader's note: needed for the release"
    note = "why: leak: private data\nleader's note: needed for the release"
    assert text.parts == plain.parts | {"note": note}
    assert noted(plain, " \n") is plain
    assert noted("ok?", "go") == "ok?\nleader's note: go"
