"""What a turn still owes an answer to, and when it is reminded."""

from typing import Any

import pytest

from chief.agent.reply_reminder import GROUP_CHAT, GROUP_REPLY, Owed, Reply, reminder
from chief.agent.text_owner import TEXT_OWNER, TEXT_REPLY, TEXTED
from chief.gate_held import held_text
from chief.gate_text import card_denied, pending_text
from chief.provider.base import SENDER_KEY
from chief.provider.images import GROUP_EARLIER, GROUP_KEY, GROUP_NEW, HOOK_KEY

POSTED = "posted p-1; the owner and everyone in the squad can read it."


def said(sender: str = "owner", group: str | None = None) -> dict[str, Any]:
    message = {"role": "user", "content": "hi", SENDER_KEY: sender}
    return message if group is None else {**message, GROUP_KEY: group}


TYPED, FROM_OWNER = said(), said(group=GROUP_NEW)
FROM_MEMBER = said("peer", GROUP_NEW)
EARLIER = said("peer", GROUP_EARLIER)


def owed(*messages: dict[str, Any], own: Reply | None = None) -> Owed:
    turn = Owed(own)
    turn.took(messages)
    return turn


@pytest.mark.parametrize(
    ("messages", "own", "due"),
    [
        ([TYPED], None, []),
        ([FROM_OWNER], None, [GROUP_REPLY]),
        ([FROM_OWNER, FROM_OWNER], None, [GROUP_REPLY]),
        ([EARLIER, FROM_OWNER], None, [GROUP_REPLY]),
        ([FROM_MEMBER], None, []),
        ([EARLIER], None, []),
        # The leader's own thread is the owner's phone.
        ([TYPED], TEXT_REPLY, [TEXT_REPLY]),
        ([FROM_OWNER], TEXT_REPLY, [GROUP_REPLY]),
        ([EARLIER, FROM_OWNER], TEXT_REPLY, [GROUP_REPLY]),
        ([TYPED, FROM_OWNER], TEXT_REPLY, [TEXT_REPLY, GROUP_REPLY]),
        ([FROM_MEMBER], TEXT_REPLY, [TEXT_REPLY]),
        ([{**TYPED, HOOK_KEY: True}], TEXT_REPLY, []),
    ],
)
def test_each_message_is_owed_an_answer_where_it_came_from(
    messages: list[dict[str, Any]], own: Reply | None, due: list[Reply]
) -> None:
    assert owed(*messages, own=own).due() == due


def test_each_answer_settles_only_its_own_chat() -> None:
    turn = owed(TYPED, FROM_OWNER, own=TEXT_REPLY)
    turn.ran(GROUP_CHAT, POSTED)
    assert turn.due() == [TEXT_REPLY]
    turn.ran(TEXT_OWNER, TEXTED)
    assert turn.due() == []


@pytest.mark.parametrize("result", ["error: a post can't be empty", "no posts"])
def test_a_refused_post_or_a_read_is_no_answer(result: str) -> None:
    turn = owed(FROM_OWNER)
    turn.ran(GROUP_CHAT, result)
    turn.ran("shell", POSTED)
    assert turn.due() == [GROUP_REPLY]


@pytest.mark.parametrize(
    "result", [pending_text(1), held_text(1, "leak"), card_denied(GROUP_CHAT)]
)
def test_an_answer_a_card_stopped_is_not_asked_for_again(result: str) -> None:
    turn = owed(FROM_OWNER)
    turn.ran(GROUP_CHAT, result)
    assert turn.due() == []


def test_a_reminder_comes_once_until_new_input_joins() -> None:
    turn = owed(FROM_OWNER)
    assert turn.remind() == [GROUP_REPLY.reminder]
    assert turn.due() == [] and turn.remind() == []
    turn.took([EARLIER, FROM_MEMBER])
    assert turn.due() == []
    turn.took([FROM_OWNER])
    assert turn.due() == [GROUP_REPLY]


def test_context_joining_leaves_a_sent_answer_sent() -> None:
    turn = owed(TYPED, own=TEXT_REPLY)
    turn.ran(TEXT_OWNER, TEXTED)
    turn.took([EARLIER])
    assert turn.due() == []


def test_a_reminder_joins_the_turn_instead_of_opening_one() -> None:
    assert reminder("x") == {"role": "user", "content": "x", "injected": True}


def test_the_group_chat_reminder_asks_for_the_call() -> None:
    assert GROUP_REPLY.reminder["content"] == (
        "Your answer to the owner's group chat message was not sent. Call the "
        "group_chat tool now with your answer. Writing [group_chat] as text sends "
        "nothing."
    )
