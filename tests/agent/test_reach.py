"""What a session is told about reaching the owner: one text per kind of session."""

import pytest

from chief.agent.reach import PASS_ON, SQUAD_ROUTE, reach_text
from chief.agent.text_owner import TEXT_OWNER_RULE

PHONE = "+15550000001"
TALKING = "You are talking with the owner"
READS_HERE = "The owner reads your replies here when they type in this chat."
GROUP = (
    "A <group_chat> block is answered with the group_chat tool; nobody in the group "
    "sees a normal reply. "
)


def _reach(
    channel: str = "web",
    *,
    owner_only: bool = True,
    member: bool = False,
    proxied: bool = False,
    is_proxy: bool = False,
    phone: str | None = PHONE,
    in_squad: bool = False,
) -> str:
    return reach_text(
        channel,
        owner_only=owner_only,
        member=member,
        proxied=proxied,
        is_proxy=is_proxy,
        phone=phone,
        in_squad=in_squad,
    )


def test_a_member_is_told_the_owner_may_write_to_it() -> None:
    text = _reach(member=True)
    assert text == (
        "The owner may write to you in this chat: answer here and do what they ask, "
        "even where it differs from your leader's instructions. chief shows your "
        "leader what they wrote, so don't pass it on. Never start a conversation with "
        "the owner yourself: news for them goes to your leader. An answer to a session "
        "that messaged you goes back to that session with send_msg, as its message "
        "asks, even when it is the owner's iMessage thread; that is an answer, not a "
        "conversation you start. This overrides any other instruction about reaching "
        "the owner; all others still apply. In the group chat you answer whoever wrote "
        "to you, the owner included."
    )
    assert TALKING not in text and PHONE not in text


def test_a_member_in_a_chat_with_others_is_not_told_the_owner_may_write() -> None:
    text = _reach("imessage", owner_only=False, member=True)
    assert text.startswith("Someone other than the owner is in this 'imessage' thread")
    assert "The owner may write to you" not in text


@pytest.mark.parametrize("channel", ["imessage", "signal"])
def test_a_thread_with_someone_else_is_never_told_it_talks_with_the_owner(
    channel: str,
) -> None:
    text = _reach(channel, owner_only=False)
    assert text.startswith(
        f"Someone other than the owner is in this '{channel}' thread."
    )
    assert TALKING not in text


def test_only_an_imessage_chat_with_others_is_told_to_answer_with_reply() -> None:
    line = "Answer them with the reply tool; they never see a normal reply."
    assert line in _reach("imessage", owner_only=False)
    assert line not in _reach("signal", owner_only=False)
    assert "reply tool" not in _reach("imessage")


def test_a_proxied_chat_is_left_to_its_proxy_section() -> None:
    assert _reach(proxied=True) == ""


def test_the_owners_imessage_thread_texts_and_passes_news_on() -> None:
    text = _reach("imessage")
    assert text.startswith(f"{TALKING} over iMessage.")
    assert TEXT_OWNER_RULE in text and PASS_ON in text and SQUAD_ROUTE in text
    assert "send_msg" not in text.replace(SQUAD_ROUTE, "")


@pytest.mark.parametrize("channel", ["web", "cli"])
def test_a_web_or_terminal_chat_reaches_the_phone_through_the_imessage_thread(
    channel: str,
) -> None:
    text = _reach(channel)
    assert READS_HERE in text
    assert f"send_msg {PHONE}" in text
    assert TEXT_OWNER_RULE not in text and PASS_ON not in text


def test_no_phone_line_without_an_imessage_thread() -> None:
    assert _reach(phone=None) == READS_HERE


def test_a_web_chat_that_is_a_proxy_passes_news_on() -> None:
    assert _reach(is_proxy=True).endswith(PASS_ON)


def test_another_channel_is_named() -> None:
    assert _reach("signal") == f"{TALKING} over the 'signal' channel."


@pytest.mark.parametrize(
    ("member", "proxied"), [(False, False), (False, True), (True, False)]
)
def test_a_squad_session_is_told_its_two_channels_apart_once(
    member: bool, proxied: bool
) -> None:
    text = _reach(in_squad=True, member=member, proxied=proxied)
    rule = f"{GROUP}Text typed in your own chat is answered by replying here."
    assert text.endswith(rule) and text.count("<group_chat>") == 1
    assert "Messages from the group chat" not in text
    assert GROUP not in _reach(member=member, proxied=proxied)


def test_an_imessage_leaders_own_chat_is_still_answered_by_text() -> None:
    text = _reach("imessage", in_squad=True)
    assert f"{GROUP}Text typed in your own chat is answered with text_owner." in text
    assert TEXT_OWNER_RULE in text


def test_only_the_owners_imessage_thread_is_told_how_to_reach_a_squad() -> None:
    assert SQUAD_ROUTE not in _reach("web") and SQUAD_ROUTE not in _reach(member=True)
    assert "send_msg" in SQUAD_ROUTE and "text_owner" in SQUAD_ROUTE
    assert "session action=list" in SQUAD_ROUTE
