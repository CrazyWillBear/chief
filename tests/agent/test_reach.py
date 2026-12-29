"""What a session is told about reaching the owner: one text per kind of session."""

import pytest

from chief.agent.reach import PASS_ON, reach_text
from chief.agent.text_owner import TEXT_OWNER_RULE

PHONE = "+15550000001"
TALKING = "You are talking with the owner"


def _reach(
    channel: str = "web",
    *,
    owner_only: bool = True,
    member: bool = False,
    proxied: bool = False,
    is_proxy: bool = False,
    phone: str | None = PHONE,
) -> str:
    return reach_text(
        channel,
        owner_only=owner_only,
        member=member,
        proxied=proxied,
        is_proxy=is_proxy,
        phone=phone,
    )


def test_a_member_is_told_its_leader_talks_to_the_owner() -> None:
    text = _reach(member=True)
    assert "do not talk to the owner; your leader does" in text
    assert "overrides any instruction about reaching the owner" in text
    assert TALKING not in text and PHONE not in text


@pytest.mark.parametrize("channel", ["imessage", "signal"])
def test_a_thread_with_someone_else_is_never_told_it_talks_with_the_owner(
    channel: str,
) -> None:
    text = _reach(channel, owner_only=False)
    assert text == f"Someone other than the owner is in this '{channel}' thread."


def test_a_proxied_chat_is_left_to_its_proxy_section() -> None:
    assert _reach(proxied=True) == ""


def test_the_owners_imessage_thread_texts_and_passes_news_on() -> None:
    text = _reach("imessage")
    assert text.startswith(f"{TALKING} over iMessage.")
    assert TEXT_OWNER_RULE in text and PASS_ON in text
    assert "send_msg" not in text


@pytest.mark.parametrize("channel", ["web", "cli"])
def test_a_web_or_terminal_chat_reaches_the_phone_through_the_imessage_thread(
    channel: str,
) -> None:
    text = _reach(channel)
    assert f"{TALKING}; they read your replies here." in text
    assert f"send_msg {PHONE}" in text
    assert TEXT_OWNER_RULE not in text and PASS_ON not in text


def test_no_phone_line_without_an_imessage_thread() -> None:
    assert _reach(phone=None) == f"{TALKING}; they read your replies here."


def test_a_web_chat_that_is_a_proxy_passes_news_on() -> None:
    assert _reach(is_proxy=True).endswith(PASS_ON)


def test_another_channel_is_named() -> None:
    assert _reach("signal") == f"{TALKING} over the 'signal' channel."
