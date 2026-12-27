"""A card's web frame, and the tag that names the squad member it is from."""

import asyncio

from chief.approvals import Card
from chief.card_frame import card_frame, tagged
from chief.gate_text import card_question
from chief.provider.base import ToolCall

CALL = ToolCall("c", "shell", {"command": "git push", "tries": 2})


async def test_a_tag_names_the_member_and_leaves_the_call_alone() -> None:
    plain = card_question(CALL, 3, saves="shell(git *)")
    card = Card(3, "web:a", plain, asyncio.Future(), "web")
    before = card_frame(card)
    assert before["thread"] == "web:a" and before["title"] == "Run this command?"

    card.shown_in, card.shown_as = "web:lead", tagged(plain, "a")

    after = card_frame(card)
    assert after == before | {
        "thread": "web:lead",
        "question": f"member a: {plain}",
        "title": "Member a: Run this command?",
    }
    assert after["args"] == [("command", "git push"), ("tries", "2")]


def test_a_tag_cannot_break_out_of_its_line() -> None:
    assert tagged("ok?", "a\nmember  b") == "member a member b: ok?"
